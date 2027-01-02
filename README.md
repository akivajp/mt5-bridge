# MT5 Bridge API

## Overview
`mt5-bridge` is a FastAPI service and CLI tool that mediates market data access and order execution between a MetaTrader 5 terminal and external applications. 

- **Server**: Runs on Windows (where MT5 is installed) and exposes a REST API.
- **Client**: Runs on any platform (Windows, Linux, macOS) and communicates with the Server to fetch data or execute trades.

## Prerequisites
- Python 3.11+
- **Server Mode**: Windows environment with MetaTrader 5 terminal installed.
- **Client Mode**: Any OS.

## Installation

### From PyPI (Recommended)

You can install `mt5-bridge` directly from PyPI:

```bash
pip install mt5-bridge
```

Once installed, you can run the `mt5-bridge` command directly.

### From Source (Development)

This project uses [uv](https://github.com/astral-sh/uv) for package management.

```bash
# Install dependencies
uv sync
```

On Linux/macOS, the `MetaTrader5` package will be skipped automatically, allowing you to use the client functionality without issues.

## Usage

The package installs a CLI command `mt5-bridge`.

### 1. Start the Server (Windows Only)

On your Windows machine with MT5:

```powershell
# Only for programs on this machine
uv run mt5-bridge server

# For other machines as well, with a key
uv run mt5-bridge server --api-key "a-long-random-string"

# Another port
uv run mt5-bridge server --port 8001
```

Without `--host`, the server listens on `127.0.0.1:8000` (this machine only), or on all network interfaces (`0.0.0.0:8000`) if an API key is set.

> **Changed in 1.10.0**: The server used to listen on all network interfaces even without a key. If clients on other machines or in WSL can no longer connect, set an API key. `--host 0.0.0.0` restores the old behavior, but then anyone who can reach the port can read your account and place orders. See [Security](#security).

> **Note**: If you are using WSL, please checkout this repository on the **Windows file system** (e.g., `C:\Work\mt5-bridge`) and run the command from PowerShell/Command Prompt. Running Windows Python directly against a directory inside WSL (UNC path like `\\wsl.localhost\Ubuntu\...`) often causes `DLL load failed` errors with libraries like NumPy.


Additional options:
- `--mt5-path "C:\Path\To\terminal64.exe"`: proper initialization
- `--api-key KEY`: Require this key from every client (default: the `MT5_BRIDGE_API_KEY` environment variable)
- `--mt5-login ID --mt5-password PASSWORD --mt5-server NAME`: Use this account. Without the password, the one saved in the terminal is used; this needs the server name, unless the account is already open in the terminal. If the login fails, all requests to the terminal fail, and no other account is used. Without `--mt5-login`, the account that is open in the terminal is used.
  - Changed in 1.10.0: unless all three were given, they were ignored without a warning. To keep using the open account, remove them.
- `--no-utc`: Disable Server Time -> UTC conversion
- `--server-timezone ZONE`: Time zone of the trade server, for exact UTC times. See [Server time](#server-time)

### 2. Use the Client (Any Platform)

From another machine (or the same one), use the client command to interact with the server.

```bash
# Check connection health
uv run mt5-bridge client --url http://192.168.1.10:8000 health

# Get server version
uv run mt5-bridge client --url http://192.168.1.10:8000 version

# List available symbols
uv run mt5-bridge client --url http://192.168.1.10:8000 symbols

# Get historical rates (M1, last 1000 bars) for XAUUSD
uv run mt5-bridge client --url http://192.168.1.10:8000 rates XAUUSD

# Get historical rates by date range (M1, 2026-01-01 to 2026-01-15)
uv run mt5-bridge client --url http://192.168.1.10:8000 rates_range XAUUSD --timeframe M1 --start 2026-01-01 --end 2026-01-15

# Get historical tick data from a specific date (count-based)
uv run mt5-bridge client --url http://192.168.1.10:8000 ticks_from XAUUSD --start 2026-01-01 --count 1000 --flags ALL

# Get historical tick data within a date range
uv run mt5-bridge client --url http://192.168.1.10:8000 ticks_range XAUUSD --start "2026-01-01 10:00:00" --end "2026-01-01 10:05:00" --flags TRADE

# Get latest tick
uv run mt5-bridge client --url http://192.168.1.10:8000 tick XAUUSD

# Get market depth (Level 2)
uv run mt5-bridge client --url http://192.168.1.10:8000 book XAUUSD

# Get account information
uv run mt5-bridge client --url http://192.168.1.10:8000 account

# List open positions (optional filters: --symbols XAUUSD,BTCUSD --magic 123456)
uv run mt5-bridge client --url http://192.168.1.10:8000 positions

# Get historical deals of the last 24 hours (or one of: --position 123456, --ticket 789012, --start 2026-01-01 --end 2026-01-02)
uv run mt5-bridge client --url http://192.168.1.10:8000 history_deals

# Send order
uv run mt5-bridge client --url http://192.168.1.10:8000 order XAUUSD BUY 0.01 --sl 2000.0 --tp 2050.0

# Close position
uv run mt5-bridge client --url http://192.168.1.10:8000 close 12345678

# Modify position
uv run mt5-bridge client --url http://192.168.1.10:8000 modify 12345678 --sl 2005.0
```

If the server requires a key, set `MT5_BRIDGE_API_KEY`, or pass `--api-key` before the subcommand (`mt5-bridge client --api-key KEY health`). In Python, use `BridgeClient(base_url, api_key="KEY")`.

If a request fails, the command exits with 1. In Python, the methods that return a list return an empty one on failure, so check `client.last_error` to tell a failure from "no data".

### JSON API

You can also access the API directly via generic HTTP clients (curl, Postman, specific libraries).

- `GET /health`
- `GET /version` (**v1.8.1+**)
- `GET /symbols` (**v1.7.2+**)
- `GET /rates/{symbol}?timeframe=M1&count=1000`
- `GET /rates_range/{symbol}?timeframe=M1&start=2026-01-01&end=2026-01-15`
- `GET /tick/{symbol}`
- `GET /book/{symbol}` (**v1.6.0+**)
- `GET /ticks_from/{symbol}?start=2026-01-01&count=1000&flags=ALL` (**v1.5.0+**)
- `GET /ticks_range/{symbol}?start=2026-01-01&end=2026-01-02&flags=ALL` (**v1.5.0+**)
- `GET /account`
- `GET /positions?symbols=XAUUSD,BTCUSD&magic=123456` (**v1.7.0+** now includes `time_msc`)
- `GET /history/deals?start=2026-01-01&end=2026-01-02`, `?position=123456` or `?ticket=789012` (**v1.8.0+**)
- `POST /order`
- `POST /close`
- `POST /modify`

Notes:
- **Dates** are unix timestamps in seconds or date strings, in UTC unless they contain a time zone.
- **Times** in the responses are converted from server time to UTC. See [Server time](#server-time) for the limits.
- **`/history/deals`** uses only the first one given of `position`, `ticket` (the ticket of the order, not of the deal) and the period. If only `start` or `end` is given, the period is open on the other side.
- **`/order`** takes `{"symbol": "XAUUSD", "type": "BUY", "volume": 0.01}` and optionally `sl`, `tp`, `comment` and `magic` (default: `123456`). If the response has a `warning`, the order was accepted but may be filled only in part. Do not send it again; check `/positions`.
- **`/close`** takes `{"ticket": 12345678}` and closes the whole position.
- **`/modify`** takes `{"ticket": 12345678, "sl": 2005.0, "update_sl": true}`, and the same with `tp` and `update_tp`. Only prices whose `update_` flag is true are changed; `0` removes one.
- If a trade request gets no answer, it may still have been executed. Check `/positions` before you retry.
- Dates without separators, such as `20260101` or `2026`, are refused because they could also be timestamps.
- **`count`** can be 1 to 1,000,000. For more, request several periods with `/rates_range` or `/ticks_range`.
- **Errors** have a JSON body with a `detail`:
  - `400` or `422`: a wrong value, such as an unknown timeframe, an unreadable date, or a volume, SL or TP that the trade server calls invalid
  - `404`: unknown symbol, or no such position
  - `409`: the position is already being closed
  - `503`: no connection to the terminal. No trade was sent
  - `500`: anything else, including refusals such as "market closed", and trades whose result is unknown
  - Changed in 1.10.0: all of these used to be `500`, except for `422` and unreadable dates.

### Server time

MetaTrader 5 returns times in the local time of the trade server, and does not say which time zone that is. By default, the bridge compares live quotes with the clock to find the *current* offset. This has two limits:

- While the market is closed, the offset cannot be found. If the bridge has not seen a live quote since it started, `/rates`, `/rates_range`, `/tick`, `/ticks_from`, `/ticks_range` and `/history/deals` return `503`. Orders and closes work, and `/positions` returns the positions with an `X-MT5-Bridge-Warning` header, because their times may be off by hours.
- Times from the other side of a daylight saving change may be off by one hour. Responses that may contain such times have the same header. The client prints it to stderr, and `client.last_warning` contains it in Python.

`--server-timezone` avoids both. Compare the clock in the Market Watch window of the terminal with UTC to find the right value:

| Server time | Value |
|---|---|
| UTC+2 in winter, UTC+3 in summer, changing with the US | `America/New_York+7` |
| UTC+2 in winter, UTC+3 in summer, changing with Europe | `Europe/Athens` |
| Always the same, for example UTC+3 | `+3` |

The two changing kinds differ only for a few weeks in March, and from late October to early November. With a wrong value, times are wrong without a warning.

> **Changed in 1.10.0**: While the offset was unknown, server time or times off by hours were returned as UTC. `--no-utc` returns server time for all requests, as before.

### Historical Tick Data (v1.5.0+)

The tick data endpoints support the following tick type flags:

| Flag | Description |
|------|-------------|
| `ALL` | All ticks |
| `INFO` | Ticks with Bid/Ask changes |
| `TRADE` | Ticks with Last/Volume changes (actual trades) |

The response includes:
- `time`: Timestamp in seconds (UTC)
- `time_msc`: Millisecond-precision timestamp (UTC)
- `bid`, `ask`, `last`, `volume`: Price and volume information
- `flags`: Tick change flags

## Security

The API can trade with your account, so limit who can reach it.

- If the client runs on the same machine, start the server without `--host`, or with `--host 127.0.0.1` if you set an API key.
- If other machines need it, set an API key with `--api-key` or `MT5_BRIDGE_API_KEY`. Clients send it in the `X-API-Key` header; requests without it get `401`. Prefer the environment variable: other users of the machine may see command lines.
- The connection is plain HTTP, so the key does not protect you from someone who can read the traffic. Do not expose the port to the internet. Use a VPN or an SSH tunnel instead.
- Orders sent by web pages of other sites (requests whose `Origin` is another site) are refused with `403`, with or without a key. Programs do not send `Origin` and are not affected.
- With an API key, the interactive documentation at `/docs` is not available from a browser.

## Architecture
- `mt5_bridge/main.py`: CLI entry point and FastAPI server definition.
- `mt5_bridge/mt5_handler.py`: Wrapper for MetaTrader5 package (guarded imports).
- `mt5_bridge/client.py`: HTTP client implementation.

## MCP (Copilot CLI) Integration
- Purpose: expose the MT5 Bridge API to Copilot CLI (MCP).
- Run MCP server:
  - `python -m mt5_bridge.mcp_server --api-base http://localhost:8000` (from source, put `uv run` in front)
- If the bridge requires an API key, set `MT5_BRIDGE_API_KEY` for the MCP server as well.
- With `--http`, the MCP server listens on `127.0.0.1:8001` (on all network interfaces up to 1.9.0). It has no authentication of its own: with `--host 0.0.0.0`, anyone who can reach the port can trade.

## License
MIT License.
