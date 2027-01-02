#!/usr/bin/env python3

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, FiniteFloat, field_validator
from typing import List, Optional
import uvicorn
import asyncio
import argparse
import ipaddress
import os
import secrets
import sys
import json
import re
import urllib.parse
from datetime import datetime, timezone
import pandas as pd
from importlib.metadata import version, PackageNotFoundError

# Try relative imports (package mode), fallback to path manipulation (script mode)
try:
    from .mt5_handler import MT5Handler, ServerTimeUnknown, ServerTimezone
    from .client import BridgeClient
except ImportError:
    sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from mt5_bridge.mt5_handler import MT5Handler, ServerTimeUnknown, ServerTimezone
    from mt5_bridge.client import BridgeClient

app = FastAPI(title="MT5 Bridge API")
mt5_handler = MT5Handler()

# 要求に必要な API キー（None なら不要）。main() が --api-key か環境変数から設定する
api_key: Optional[str] = None

def is_loopback(host: str) -> bool:
    """Whether only this machine can reach a server that listens on `host`."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False

def default_host(key: Optional[str]) -> str:
    """Address to listen on without --host: other machines can connect only if a key is set.

    --host が無いときの待ち受け先。キーが無ければ、このマシンからの接続だけを受け付ける
    """
    return "0.0.0.0" if key else "127.0.0.1"

def is_foreign_origin(origin: str, host: str) -> bool:
    """Whether a browser sent the request from a page of another site.

    Other pages must not trade through a bridge their visitor can reach. A public
    domain name is foreign even if it matches `Host`: its owner can point it at the
    visitor's own network (DNS rebinding).
    """
    page = urllib.parse.urlsplit(origin)
    if page.netloc.lower() != host.lower():
        return True
    name = page.hostname or ""
    try:
        ipaddress.ip_address(name)
        return False
    except ValueError:
        return "." in name

@app.middleware("http")
async def check_access(request: Request, call_next):
    """Refuse requests without the API key, and trades requested by other websites."""
    if api_key is not None:
        given = request.headers.get("x-api-key", "")
        if not secrets.compare_digest(given.encode(), api_key.encode()):
            return JSONResponse({"detail": "Missing or wrong API key (X-API-Key header)"}, status_code=401)
    # プログラムからの要求には Origin が付かない。ブラウザは GET・HEAD 以外に必ず付ける
    origin = request.headers.get("origin")
    if origin is not None and request.method not in ("GET", "HEAD", "OPTIONS"):
        if is_foreign_origin(origin, request.headers.get("host", "")):
            return JSONResponse({"detail": "Requests from other websites are not allowed"}, status_code=403)
    return await call_next(request)

@app.exception_handler(ServerTimeUnknown)
async def server_time_unknown(request: Request, exc: ServerTimeUnknown):
    """Answer 503 instead of times that may be wrong by hours / 数時間ずれうる時刻を返さずに 503 を返す"""
    return JSONResponse({"detail": str(exc)}, status_code=503)

def add_time_warning(response: Response, rows: list) -> None:
    """Tell in a header that the times may be off / 時刻がずれている可能性を、応答のヘッダーで知らせる"""
    warning = mt5_handler.time_warning([row["time"] for row in rows])
    if warning:
        response.headers["X-MT5-Bridge-Warning"] = warning

@app.exception_handler(RequestValidationError)
async def refuse_invalid_request(request: Request, exc: RequestValidationError):
    """Answer 422 even if the request contains NaN, which JSON cannot repeat / NaN を含む要求にも 500 ではなく 422 を返す"""
    try:
        return await request_validation_exception_handler(request, exc)
    except ValueError:
        errors = [{key: error[key] for key in ("type", "loc", "msg")} for error in exc.errors()]
        return JSONResponse({"detail": errors}, status_code=422)

# Most bars or ticks in one answer; all of them are held in memory / 1回の応答の最大の件数（全件をメモリーに載せるため）
MAX_COUNT = 1_000_000

TIMEFRAMES = ("M1", "M5", "M15", "M30", "H1", "H4", "D1", "W1", "MN1")

def looks_like_date(val: str) -> bool:
    """Whether digits are a year, month, day or minute rather than a timestamp, e.g. 20240101.

    As timestamps, they would be in 1970 or after the year 8000 / タイムスタンプとしては 1970 年か 8000 年以降になる値
    """
    return val.isascii() and val.isdigit() and len(val) in (4, 6, 8, 12) and 1970 <= int(val[:4]) < 2100

def parse_datetime(val: str) -> int:
    """Parse a string as a unix timestamp or a datetime string."""
    val = val.strip()
    if looks_like_date(val):
        # Neither guess is safe, so ask / どちらの意味か決めつけず、書き直してもらう
        raise ValueError(f"{val} would be read as a unix timestamp in seconds; write dates as YYYY-MM-DD")
    try:
        # Try as a numeric timestamp first
        return int(float(val))
    except ValueError:
        # "+" in a URL means a space, which would turn the offset +09:00 into the time 09:00 /
        # URL の中の + は空白になる。+09:00 が 09:00 という時刻として読まれないように戻す
        val = re.sub(r"(\d:\d\d(?:\.\d+)?) (\d\d:?\d\d)$", r"\1+\2", val)
        # Try as a datetime string using pandas for flexibility
        dt = pd.to_datetime(val)
        if dt.tzinfo is None:
            # Assume UTC if no timezone is provided
            dt = dt.tz_localize('UTC')
        else:
            # Convert to UTC if a timezone is provided
            dt = dt.tz_convert('UTC')
        return int(dt.timestamp())

def query_datetime(val: str) -> datetime:
    """Parse a date in a query, or answer 400 / 問い合わせの日時を読む（読めなければ 400 を返す）"""
    try:
        # Also fails for timestamps out of range, e.g. in milliseconds / ミリ秒の値など、範囲外の値もここで失敗する
        return datetime.fromtimestamp(parse_datetime(val), tz=timezone.utc)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid date format: {e}")

def check_timeframe(timeframe: str) -> None:
    """Answer 400 for unknown timeframes / 不明な時間足には 400 を返す"""
    if timeframe not in TIMEFRAMES:
        raise HTTPException(status_code=400, detail=f"timeframe must be one of {', '.join(TIMEFRAMES)}: {timeframe}")

def failure(detail: str) -> HTTPException:
    """The error for a failed handler call, with a status that fits the reason / 失敗の理由に合ったステータスのエラーを作る"""
    status = mt5_handler.take_failure_status()
    reason = {404: "unknown symbol", 503: "no connection to the MT5 terminal"}.get(status)
    return HTTPException(status_code=status, detail=f"{detail}: {reason}" if reason else detail)

def check_tick_flags(flags: str) -> None:
    """Answer 400 for unknown tick types instead of returning all ticks / 不明な種類を ALL とみなさず 400 を返す"""
    if flags.upper() not in ("ALL", "INFO", "TRADE"):
        raise HTTPException(status_code=400, detail=f"flags must be ALL, INFO or TRADE: {flags}")

class Rate(BaseModel):
    time: int
    open: float
    high: float
    low: float
    close: float
    tick_volume: int
    spread: int
    real_volume: int

class Tick(BaseModel):
    time: int
    time_msc: int
    bid: float
    ask: float
    last: float
    volume: int

class HistoricalTick(BaseModel):
    """過去ティックデータのモデル（ミリ秒精度対応）"""
    time: int              # 秒単位のタイムスタンプ (UTC)
    time_msc: int          # ミリ秒単位のタイムスタンプ (UTC)
    bid: float
    ask: float
    last: float
    volume: int
    flags: int             # ティック変更フラグ (Bid/Ask/Last/Volumeの変更種別)

class BookItem(BaseModel):
    """板情報のアイテムモデル"""
    type: str              # BUY, SELL, BUY_MARKET, SELL_MARKET, OTHER
    price: float
    volume: float
    #volume_real: float
    volume_dbl: float

class Account(BaseModel):
    login: int
    balance: float
    equity: float
    margin: float
    margin_free: float
    margin_level: float
    leverage: int
    currency: str
    server: str

class Position(BaseModel):
    ticket: int
    symbol: str
    type: str
    volume: float
    price_open: float
    comment: str
    magic: int
    sl: float
    tp: float
    price_current: float
    profit: float
    time: int
    time_msc: int

class Deal(BaseModel):
    ticket: int
    order: int
    time: int
    time_msc: int
    type: str
    entry: str
    position_id: int
    volume: float
    price: float
    commission: float
    swap: float
    profit: float
    comment: str
    magic: int
    symbol: str

async def monitor_connection():
    """Periodically check MT5 connection and reconnect if needed."""
    while True:
        try:
            if not mt5_handler.check_connection():
                print("WARNING: MT5 connection lost. Reconnecting...")
            await asyncio.sleep(5)  # Check every 5 seconds
        except Exception as e:
            print(f"Error in connection monitor: {e}")
            await asyncio.sleep(5)

@app.on_event("startup")
async def startup_event():
    """Initialize MT5 connection on startup."""
    # Only try to initialize if we are on Windows (checked in main types, but safe here too)
    if sys.platform == "win32":
        if not mt5_handler.initialize():
            print("WARNING: Failed to initialize MT5 on startup. Will retry in background.")
        
        # Start connection monitor
        asyncio.create_task(monitor_connection())
    else:
        print("Non-Windows platform detected: MT5 connection disabled.")

@app.on_event("shutdown")
async def shutdown_event():
    """Shutdown MT5 connection."""
    mt5_handler.shutdown()

@app.get("/health")
def health_check():
    try:
        app_version = version("mt5-bridge")
    except PackageNotFoundError:
        app_version = "unknown"
    return {
        "status": "ok", 
        "mt5_connected": mt5_handler.connected,
        "version": app_version
    }

@app.get("/version")
def get_version():
    """現在稼働中の mt5-bridge パッケージのバージョンを取得します。"""
    try:
        return {"version": version("mt5-bridge")}
    except PackageNotFoundError:
        return {"version": "unknown"}

@app.get("/symbols", response_model=List[str])
def get_symbols():
    symbols = mt5_handler.get_symbols()
    if symbols is None:
        raise failure("Failed to get symbols")
    return symbols

@app.get("/rates/{symbol:path}", response_model=List[Rate])
def get_rates(
    response: Response,
    symbol: str, 
    timeframe: str = Query(..., description="Timeframe (e.g., M1, H1)"), 
    count: int = Query(1000, ge=1, le=MAX_COUNT, description="Number of bars")
):
    check_timeframe(timeframe)
    rates = mt5_handler.get_rates(symbol, timeframe, count)
    if rates is None:
        raise failure(f"Failed to get rates for {symbol}")
    add_time_warning(response, rates)
    return rates

@app.get("/rates_range/{symbol:path}", response_model=List[Rate])
def get_rates_range(
    response: Response,
    symbol: str,
    timeframe: str = Query(..., description="Timeframe (e.g., M1, H1)"),
    start: str = Query(..., description="Start timestamp or datetime string (UTC)"),
    end: str = Query(..., description="End timestamp or datetime string (UTC)")
):
    date_from = query_datetime(start)
    date_to = query_datetime(end)
    check_timeframe(timeframe)
    rates = mt5_handler.get_rates_range(symbol, timeframe, date_from, date_to)
    if rates is None:
        raise failure(f"Failed to get rates range for {symbol}")
    add_time_warning(response, rates)
    return rates

@app.get("/tick/{symbol:path}", response_model=Tick)
def get_tick(symbol: str):
    tick = mt5_handler.get_tick(symbol)
    if tick is None:
        raise failure(f"Failed to get tick for {symbol}")
    return tick

@app.get("/book/{symbol:path}", response_model=List[BookItem])
def get_book(symbol: str):
    book = mt5_handler.get_market_book(symbol)
    if book is None:
        raise failure(f"Failed to get market book for {symbol}")
    return book

@app.get("/ticks_from/{symbol:path}", response_model=List[HistoricalTick])
def get_ticks_from(
    response: Response,
    symbol: str,
    start: str = Query(..., description="Start timestamp or datetime string (UTC)"),
    count: int = Query(1000, ge=1, le=MAX_COUNT, description="Number of ticks to retrieve"),
    flags: str = Query("ALL", description="Tick type: ALL, INFO (bid/ask changes), TRADE (last/volume changes)")
):
    """
    Get up to `count` historical ticks from a date / 指定日時から、指定した件数までの過去ティックを取得する
    """
    check_tick_flags(flags)
    date_from = query_datetime(start)
    ticks = mt5_handler.get_ticks_from(symbol, date_from, count, flags)
    if ticks is None:
        raise failure(f"Failed to get ticks from {symbol}")
    add_time_warning(response, ticks)
    return ticks

@app.get("/ticks_range/{symbol:path}", response_model=List[HistoricalTick])
def get_ticks_range(
    response: Response,
    symbol: str,
    start: str = Query(..., description="Start timestamp or datetime string (UTC)"),
    end: str = Query(..., description="End timestamp or datetime string (UTC)"),
    flags: str = Query("ALL", description="Tick type: ALL, INFO (bid/ask changes), TRADE (last/volume changes)")
):
    """
    Get the historical ticks between two dates / 指定した期間の過去ティックを取得する

    A long range may take a while / 期間が長いと時間がかかることがある
    """
    date_from = query_datetime(start)
    date_to = query_datetime(end)
    check_tick_flags(flags)
    ticks = mt5_handler.get_ticks_range(symbol, date_from, date_to, flags)
    if ticks is None:
        raise failure(f"Failed to get ticks range for {symbol}")
    add_time_warning(response, ticks)
    return ticks

@app.get("/account", response_model=Account)
def get_account():
    account = mt5_handler.get_account_info()
    if account is None:
        raise failure("Failed to get account info")
    return account

@app.get("/positions", response_model=List[Position])
def get_positions(
    response: Response,
    symbols: Optional[str] = Query(None, description="Comma-separated list of symbols to filter (e.g., 'XAUUSD,BTCUSD')"),
    magic: Optional[int] = Query(None, description="Magic number to filter positions by"),
):
    # symbols パラメータがあればリストに変換
    symbol_list = None
    if symbols:
        symbol_list = [s.strip() for s in symbols.split(",") if s.strip()]
        if not symbol_list:
            symbol_list = None
    
    positions = mt5_handler.get_positions(symbols=symbol_list, magic=magic)
    if positions is None:
        raise failure("Failed to get positions")
    add_time_warning(response, positions)
    return positions

@app.get("/history/deals", response_model=List[Deal])
def get_history_deals(
    response: Response,
    position: Optional[int] = Query(None, description="Position ID to filter deals by"),
    ticket: Optional[int] = Query(None, description="Order ticket to filter deals by"),
    start: Optional[str] = Query(None, description="Start timestamp or datetime string (UTC)"),
    end: Optional[str] = Query(None, description="End timestamp or datetime string (UTC)"),
):
    dt_from = query_datetime(start) if start else None
    dt_to = query_datetime(end) if end else None

    deals = mt5_handler.get_history_deals(
        position=position,
        ticket=ticket,
        date_from=dt_from,
        date_to=dt_to
    )
    if deals is None:
        raise failure("Failed to get historical deals")
    add_time_warning(response, deals)
    return deals

class OrderRequest(BaseModel):
    symbol: str
    type: str # "BUY" or "SELL"
    # NaN and infinity are valid in JSON for Python / Python の JSON は NaN や無限大も受け付けるので、ここで断る
    volume: FiniteFloat
    sl: FiniteFloat = 0.0
    tp: FiniteFloat = 0.0
    comment: str = ""
    magic: int = 123456

    @field_validator("type")
    @classmethod
    def check_type(cls, value: str) -> str:
        """Accept BUY and SELL in any case / 大文字・小文字を問わず BUY と SELL だけを受け付ける"""
        if value.upper() not in ("BUY", "SELL"):
            raise ValueError("must be BUY or SELL")
        return value.upper()

class CloseRequest(BaseModel):
    ticket: int

class ModifyRequest(BaseModel):
    ticket: int
    sl: Optional[FiniteFloat] = None
    tp: Optional[FiniteFloat] = None
    update_sl: bool = False
    update_tp: bool = False

@app.post("/order")
def send_order(order: OrderRequest):
    ticket, error = mt5_handler.send_order(
        order.symbol, 
        order.type, 
        order.volume, 
        order.sl, 
        order.tp, 
        order.comment,
        magic=order.magic
    )
    if ticket is None:
        detail = error or "Failed to send order"
        raise HTTPException(status_code=mt5_handler.take_failure_status(), detail=detail)
    if error:
        # The order is live, so this is not an error / 注文は有効なので、エラーにはしない
        return {"status": "ok", "ticket": ticket, "warning": error}
    return {"status": "ok", "ticket": ticket}

@app.post("/close")
def close_position(req: CloseRequest):
    success, message = mt5_handler.close_position(req.ticket)
    if not success:
        raise HTTPException(status_code=mt5_handler.take_failure_status(), detail=f"Failed to close position: {message}")
    return {"status": "ok"}

@app.post("/modify")
def modify_position(req: ModifyRequest):
    success, message = mt5_handler.modify_position(
        req.ticket,
        req.sl,
        req.tp,
        req.update_sl,
        req.update_tp,
    )
    if not success:
        raise HTTPException(status_code=mt5_handler.take_failure_status(), detail=f"Failed to modify position: {message}")
    return {"status": "ok"}

def main():
    parser = argparse.ArgumentParser(description="MT5 Bridge CLI")
    
    try:
        app_version = version("mt5-bridge")
    except PackageNotFoundError:
        app_version = "unknown"

    parser.add_argument(
        "--version",
        action="version",
        version=f"mt5-bridge version: {app_version}\nPython version: {sys.version}"
    )

    subparsers = parser.add_subparsers(dest="command", help="Command to run")

    # Serve command
    server_parser = subparsers.add_parser("server", help="Run MT5 Bridge Server (Windows Only)")
    server_parser.add_argument(
        "--host",
        default=None,
        help="Host interface to bind (default: 0.0.0.0 with an API key, 127.0.0.1 without one)",
    )
    server_parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Port to listen on (default: 8000)",
    )
    server_parser.add_argument("--mt5-path", default=None, help="Path to MT5 executable")
    server_parser.add_argument("--mt5-login", type=int, default=None, help="MT5 Login ID (default: the account that is open in the terminal)")
    server_parser.add_argument("--mt5-password", default=None, help="MT5 Password (default: the one saved in the terminal)")
    server_parser.add_argument("--mt5-server", default=None, help="MT5 Server Name (needed to log in without a password, unless the account is already open)")
    server_parser.add_argument(
        "--api-key",
        default=os.getenv("MT5_BRIDGE_API_KEY"),
        help="Require this key in the X-API-Key header (default: env MT5_BRIDGE_API_KEY; no key if unset)",
    )
    server_parser.add_argument("--no-utc", action="store_true", help="Disable UTC conversion")
    server_parser.add_argument(
        "--server-timezone",
        default=None,
        metavar="ZONE",
        help="Time zone of the trade server, e.g. Europe/Athens, America/New_York+7 or +3 "
        "(default: estimate the current offset from live quotes)",
    )

    # Client command
    client_parser = subparsers.add_parser("client", help="Run MT5 Bridge Client")
    client_parser.add_argument("--url", default="http://localhost:8000", help="Server URL")
    client_parser.add_argument(
        "--api-key",
        default=os.getenv("MT5_BRIDGE_API_KEY"),
        help="API key of the server (default: env MT5_BRIDGE_API_KEY)",
    )
    
    client_subs = client_parser.add_subparsers(dest="client_command", help="Client command", required=True)
    
    # Client Subcommands
    client_subs.add_parser("health", help="Check server health")
    
    client_subs.add_parser("version", help="Get server version")
    
    client_subs.add_parser("symbols", help="List all available symbols")
    
    rates_p = client_subs.add_parser("rates", help="Get historical rates")
    rates_p.add_argument("symbol", type=str)
    rates_p.add_argument("--timeframe", default="M1")
    rates_p.add_argument("--count", type=int, default=1000)
    
    # 日付範囲指定でのレート取得コマンド
    rates_range_p = client_subs.add_parser("rates_range", help="Get historical rates by date range")
    rates_range_p.add_argument("symbol", type=str)
    rates_range_p.add_argument("--timeframe", default="M1", help="Timeframe (e.g. M1, H1)")
    rates_range_p.add_argument("--start", type=str, required=True, help="Start timestamp or datetime string (e.g. 2025-01-01)")
    rates_range_p.add_argument("--end", type=str, required=True, help="End timestamp or datetime string (e.g. 2025-01-01 12:00)")

    tick_p = client_subs.add_parser("tick", help="Get latest tick")
    tick_p.add_argument("symbol", type=str)
    
    client_subs.add_parser("account", help="Get account information")

    positions_p = client_subs.add_parser("positions", help="Get open positions")
    positions_p.add_argument("--symbols", help="Comma-separated list of symbols (e.g. BTCUSD,ETHUSD)")
    positions_p.add_argument("--magic", type=int, help="Magic number filter")

    # Order command
    order_p = client_subs.add_parser("order", help="Send a market order")
    order_p.add_argument("symbol", type=str)
    order_p.add_argument("type", type=str, choices=["BUY", "SELL"])
    order_p.add_argument("volume", type=float)
    order_p.add_argument("--sl", type=float, default=0.0)
    order_p.add_argument("--tp", type=float, default=0.0)
    order_p.add_argument("--comment", type=str, default="")
    order_p.add_argument("--magic", type=int, default=123456)

    # Close command
    close_p = client_subs.add_parser("close", help="Close a position")
    close_p.add_argument("ticket", type=int)

    # Modify command
    modify_p = client_subs.add_parser("modify", help="Modify position SL/TP")
    modify_p.add_argument("ticket", type=int)
    modify_p.add_argument("--sl", type=float, default=None)
    modify_p.add_argument("--tp", type=float, default=None)

    # Tick data commands (for tick scalping / high-frequency trading research)
    ticks_from_p = client_subs.add_parser("ticks_from", help="Get historical ticks from a specific date")
    ticks_from_p.add_argument("symbol", type=str)
    ticks_from_p.add_argument("--start", type=str, required=True, help="Start timestamp or datetime string (e.g. 2025-01-01)")
    ticks_from_p.add_argument("--count", type=int, default=1000, help="Number of ticks to retrieve")
    ticks_from_p.add_argument("--flags", type=str, default="ALL", choices=["ALL", "INFO", "TRADE"], 
                               help="Tick type: ALL, INFO (bid/ask), TRADE (last/volume)")
    
    ticks_range_p = client_subs.add_parser("ticks_range", help="Get historical ticks within a date range")
    ticks_range_p.add_argument("symbol", type=str)
    ticks_range_p.add_argument("--start", type=str, required=True, help="Start timestamp or datetime string")
    ticks_range_p.add_argument("--end", type=str, required=True, help="End timestamp or datetime string")
    ticks_range_p.add_argument("--flags", type=str, default="ALL", choices=["ALL", "INFO", "TRADE"],
                                help="Tick type: ALL, INFO (bid/ask), TRADE (last/volume)")

    # Market Book (Level 2) command
    book_p = client_subs.add_parser("book", help="Get current market depth (Level 2)")
    book_p.add_argument("symbol", type=str)

    # History deals command
    history_deals_p = client_subs.add_parser("history_deals", help="Get historical deals (completed transactions)")
    history_deals_p.add_argument("--position", type=int, help="Filter by Position ID")
    history_deals_p.add_argument("--ticket", type=int, help="Filter by the ticket of the order")
    history_deals_p.add_argument("--start", type=str, help="Start timestamp or datetime string (UTC)")
    history_deals_p.add_argument("--end", type=str, help="End timestamp or datetime string (UTC)")

    args = parser.parse_args()

    if args.command == "server":
        if sys.platform != "win32":
            print("Error: Server functionality is only supported on Windows.")
            sys.exit(1)

        # These alone do not select an account, so they would be ignored / 口座の番号が無いと使い道が無く、無視されてしまう
        if args.mt5_login is None and (args.mt5_password or args.mt5_server):
            server_parser.error("--mt5-password and --mt5-server need --mt5-login")

        # Configure MT5 handler with CLI args
        if args.mt5_path:
            mt5_handler.program_path = args.mt5_path
        if args.mt5_login is not None:
            mt5_handler.login = args.mt5_login
        if args.mt5_password:
            mt5_handler.password = args.mt5_password
        if args.mt5_server:
            mt5_handler.server = args.mt5_server
        
        # Configure UTC conversion
        if args.server_timezone is not None:
            if args.no_utc:
                server_parser.error("--server-timezone and --no-utc cannot be used together")
            try:
                mt5_handler.server_timezone = ServerTimezone(args.server_timezone)
            except ValueError as e:
                server_parser.error(str(e))
        mt5_handler.use_utc = not args.no_utc
        if mt5_handler.use_utc:
            print("UTC conversion enabled (Server Time -> UTC)")
        else:
            print("UTC conversion disabled (Raw Server Time)")

        # 空文字列は「キーなし」とみなす（空のキーで守られていると誤解させない）
        global api_key
        api_key = args.api_key or None
        host = args.host or default_host(api_key)
        if not args.host and api_key is None:
            # Tell people whose clients on other machines cannot connect any more /
            # ほかのマシンからつながらなくなった人が、理由と直し方に気づけるようにする
            print(
                f"NOTE: Listening on {host} only, because neither --host nor an API key is set. For clients on "
                "other machines (or in WSL), set --api-key (or MT5_BRIDGE_API_KEY), or pass --host 0.0.0.0.",
                file=sys.stderr,
            )
        if api_key is None and not is_loopback(host):
            print(
                f"WARNING: Listening on {host} without an API key. Anyone who can reach port "
                f"{args.port} can read the account and trade with it. Use --host 127.0.0.1, or set "
                "--api-key (or MT5_BRIDGE_API_KEY).",
                file=sys.stderr,
            )

        # Run Server
        uvicorn.run(app, host=host, port=args.port)

    elif args.command == "client":
        client = BridgeClient(base_url=args.url, api_key=args.api_key)
        if args.client_command == "health":
            print(json.dumps(client.check_health(), indent=2))
        elif args.client_command == "version":
            print(json.dumps(client.get_version(), indent=2))
        elif args.client_command == "symbols":
            print(json.dumps(client.get_symbols(), indent=2))
        elif args.client_command == "rates":
            print(json.dumps(client.get_rates(args.symbol, args.timeframe, args.count), indent=2))
        elif args.client_command == "rates_range":
            try:
                start_ts = parse_datetime(args.start)
                end_ts = parse_datetime(args.end)
                print(json.dumps(client.get_rates_range(args.symbol, args.timeframe, start_ts, end_ts), indent=2))
            except Exception as e:
                print(f"Error parsing date: {e}")
                sys.exit(1)
        elif args.client_command == "tick":
            print(json.dumps(client.get_tick(args.symbol), indent=2))
        elif args.client_command == "account":
            print(json.dumps(client.get_account_info(), indent=2))
        elif args.client_command == "positions":
            symbols = args.symbols.split(",") if args.symbols else None
            print(json.dumps(client.get_positions(symbols=symbols, magic=args.magic), indent=2))
        elif args.client_command == "order":
            print(json.dumps(client.send_order(
                args.symbol, args.type, args.volume, args.sl, args.tp, args.comment, args.magic
            ), indent=2))
        elif args.client_command == "close":
            print(json.dumps(client.close_position(args.ticket), indent=2))
        elif args.client_command == "modify":
            print(json.dumps(client.modify_position(args.ticket, args.sl, args.tp), indent=2))
        elif args.client_command == "ticks_from":
            try:
                start_ts = parse_datetime(args.start)
                result = client.get_ticks_from(args.symbol, start_ts, args.count, args.flags)
                print(f"Retrieved {len(result)} ticks")
                print(json.dumps(result[:10] if len(result) > 10 else result, indent=2))
                if len(result) > 10:
                    print(f"... and {len(result) - 10} more ticks")
            except Exception as e:
                print(f"Error: {e}")
                sys.exit(1)
        elif args.client_command == "ticks_range":
            try:
                start_ts = parse_datetime(args.start)
                end_ts = parse_datetime(args.end)
                result = client.get_ticks_range(args.symbol, start_ts, end_ts, args.flags)
                print(f"Retrieved {len(result)} ticks")
                print(json.dumps(result[:10] if len(result) > 10 else result, indent=2))
                if len(result) > 10:
                    print(f"... and {len(result) - 10} more ticks")
            except Exception as e:
                print(f"Error: {e}")
                sys.exit(1)
        elif args.client_command == "book":
            print(json.dumps(client.get_book(args.symbol), indent=2))
        elif args.client_command == "history_deals":
            try:
                start_ts = parse_datetime(args.start) if args.start else None
                end_ts = parse_datetime(args.end) if args.end else None
                print(json.dumps(client.get_history_deals(
                    position=args.position,
                    ticket=args.ticket,
                    start=start_ts,
                    end=end_ts
                ), indent=2))
            except Exception as e:
                print(f"Error: {e}")
                sys.exit(1)
        if client.last_error is not None:
            sys.exit(1)
    else:
        parser.print_help()

if __name__ == "__main__":
    main()
