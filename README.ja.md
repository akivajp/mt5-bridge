# MT5 Bridge API

## 概要
`mt5-bridge`はMetaTrader 5ターミナルと外部アプリケーションの間で市場データの取得や注文実行を仲介するためのFastAPIサービス兼CLIツールです。

- **サーバー機能**: MetaTrader 5がインストールされたWindows環境で動作し、REST API機能を提供します。
- **クライアント機能**: Windows、Linux、macOSなど任意のOSで動作し、サーバーと通信してデータの取得や注文を行います。

## 前提条件
- Python 3.11以上
- **サーバーモード**: MetaTrader 5ターミナルがインストールされたWindows環境。
- **クライアントモード**: 任意のOS環境。

## インストール

### PyPI から (推奨)

```bash
pip install mt5-bridge
```

インストールすると、`mt5-bridge` コマンドをそのまま実行できます。

### ソースから (開発用)

本プロジェクトはパッケージ管理に [uv](https://github.com/astral-sh/uv) を使用しています。

```bash
# 依存関係のインストール
uv sync
```

LinuxやmacOS環境では、Windows専用の `MetaTrader5` パッケージは自動的にスキップされ、クライアント機能のみが利用可能な状態でインストールされます。

## 使い方

以下の例はソースから使う場合のものです。PyPI からインストールした場合は、先頭の `uv run` を外してください。

### 1. サーバーの起動 (Windowsのみ)

MT5がインストールされているWindowsマシンで実行します:

```powershell
# このマシンのプログラムからだけ使う (クライアントも同じマシンで動かすなら、こちらを推奨)
uv run mt5-bridge server --host 127.0.0.1

# ほかのマシンからも使う (API キーを設定)
uv run mt5-bridge server --api-key "長くてランダムな文字列"

# ポートを変える
uv run mt5-bridge server --host 127.0.0.1 --port 8001
```

> **警告**: `--host` を付けないと、**すべてのネットワークインターフェース** (`0.0.0.0:8000`) で待ち受けます。API キーも設定していなければ、このポートに接続できる人は誰でも、口座の情報を見たり注文を出したりできます。[セキュリティ](#セキュリティ)も読んでください。

> **注意**: WSL上のディレクトリ（`\\wsl.localhost\...`）にあるソースコードをWindows側のPythonで直接実行すると、NumPyなどのライブラリ読み込み時（DLLロード）にエラーが発生する場合があります。サーバー機能を利用する際は、必ず**Windows側のローカルフォルダ**（例: `C:\Work\mt5-bridge`）にリポジトリを配置して実行してください。


主なオプション:
- `--mt5-path "C:\Path\To\terminal64.exe"`: MT5のパスを明示的に指定して初期化
- `--api-key KEY`: クライアントにこのキーを要求する（既定は環境変数 `MT5_BRIDGE_API_KEY` の値）
- `--mt5-login ID --mt5-password PASSWORD --mt5-server NAME`: この口座にログインする（3つとも必要。そろっていなければ、端末で使用中の口座を使います）
- `--no-utc`: サーバー時間をUTCに変換せず、そのまま返す（デフォルトはUTC変換有効）

### 2. クライアントの利用 (任意のプラットフォーム)

別のマシン（または同一マシン）からクライアントコマンドでサーバーを操作できます。

```bash
# サーバーのヘルスチェック
uv run mt5-bridge client --url http://192.168.1.10:8000 health

# サーバーのバージョン取得
uv run mt5-bridge client --url http://192.168.1.10:8000 version

# 利用可能なシンボル一覧の取得
uv run mt5-bridge client --url http://192.168.1.10:8000 symbols

# 過去レートの取得 (M1, 最新1000本) - シンボル: XAUUSD
uv run mt5-bridge client --url http://192.168.1.10:8000 rates XAUUSD

# 最新ティックの取得
uv run mt5-bridge client --url http://192.168.1.10:8000 tick XAUUSD

# 板情報 (Level 2) の取得
uv run mt5-bridge client --url http://192.168.1.10:8000 book XAUUSD

# 口座情報の取得
uv run mt5-bridge client --url http://192.168.1.10:8000 account

# 保有ポジションの一覧表示 (オプション: --symbols XAUUSD,BTCUSD --magic 123456)
uv run mt5-bridge client --url http://192.168.1.10:8000 positions

# 取引履歴（約定履歴）の取得。指定がなければ直近24時間 (--position 123456、--ticket 789012、--start 2025-01-01 --end 2025-01-02 のいずれかを指定可)
uv run mt5-bridge client --url http://192.168.1.10:8000 history_deals

# 指定期間のレート取得 (タイムスタンプまたは日時文字列)
uv run mt5-bridge client --url http://192.168.1.10:8000 rates_range XAUUSD --timeframe M1 --start 2025-01-01 --end 2025-01-02

# 過去ティックデータ取得 (指定日時から件数指定)
uv run mt5-bridge client --url http://192.168.1.10:8000 ticks_from XAUUSD --start 2025-01-01 --count 1000 --flags ALL

# 過去ティックデータ取得 (日時範囲指定)
uv run mt5-bridge client --url http://192.168.1.10:8000 ticks_range XAUUSD --start "2025-01-01 10:00:00" --end "2025-01-01 10:05:00" --flags TRADE

# 新規注文 (例: XAUUSD 0.01ロット 買い, SL 2000.0, TP 2050.0)
uv run mt5-bridge client --url http://192.168.1.10:8000 order XAUUSD BUY 0.01 --sl 2000.0 --tp 2050.0

# ポジション決済 (チケット番号指定)
uv run mt5-bridge client --url http://192.168.1.10:8000 close 12345678

# ポジション変更 (SL/TP更新)
uv run mt5-bridge client --url http://192.168.1.10:8000 modify 12345678 --sl 2005.0
```

サーバーに API キーを設定した場合は、環境変数 `MT5_BRIDGE_API_KEY` を設定するか、サブコマンドの前に `--api-key` を付けます（`mt5-bridge client --api-key KEY health`）。Python からは `BridgeClient(base_url, api_key="KEY")` のように渡します。

要求が失敗すると、コマンドは終了コード 1 で終わります。Python では、一覧を返すメソッドは失敗したときにも空の一覧を返すので、データがない場合と区別するには `client.last_error` を確認してください。

### JSON API

curl などの HTTP クライアントやライブラリから、API を直接呼び出すこともできます。

- `GET /health`
- `GET /version` (**v1.8.1~**)
- `GET /symbols` (**v1.7.2~**)
- `GET /rates/{symbol}?timeframe=M1&count=1000`
- `GET /rates_range/{symbol}?timeframe=M1&start=2025-01-01&end=2025-01-02`
- `GET /tick/{symbol}`
- `GET /book/{symbol}` (**v1.6.0~**)
- `GET /ticks_from/{symbol}?start=2025-01-01&count=1000&flags=ALL` (**v1.5.0~**)
- `GET /ticks_range/{symbol}?start=2025-01-01&end=2025-01-02&flags=ALL` (**v1.5.0~**)
- `GET /account`
- `GET /positions?symbols=XAUUSD,BTCUSD&magic=123456` (**v1.7.0~** で `time_msc` を追加)
- `GET /history/deals?start=2025-01-01&end=2025-01-02`、`?position=123456`、`?ticket=789012` のいずれか (**v1.8.0~**)
- `POST /order`
- `POST /close`
- `POST /modify`

補足:
- **日時**は、秒単位の UNIX タイムスタンプか日時の文字列で指定します。タイムゾーンの指定がなければ UTC とみなします。
- **時刻の変換**: MetaTrader 5 の時刻はサーバーの現地時間です。**現在の**時差で UTC に変換するので、夏時間の切り替えをまたいだ過去の時刻は1時間ずれます。
- **`/history/deals`** は、`position`、`ticket`（約定ではなく注文のチケット）、期間のうち、最初に指定のあるものだけを使います。`start` と `end` の片方だけを指定すると、もう片方は無制限になります。
- **`/order`** には `{"symbol": "XAUUSD", "type": "BUY", "volume": 0.01}` を送ります。`sl`、`tp`、`comment`、`magic`（既定は `123456`）も指定できます。応答に `warning` があれば、注文は受け付けられましたが、一部しか約定していない可能性があります。送り直さずに `/positions` を確認してください。
- **`/close`** には `{"ticket": 12345678}` を送ります。ポジションの全量を決済します。
- **`/modify`** には `{"ticket": 12345678, "sl": 2005.0, "update_sl": true}` を送ります。`tp` と `update_tp` も同様です。`update_` のフラグが true の価格だけが変わり、`0` を指定すると取り消します。
- 取引の要求に応答がなかった場合でも、実行されていることがあります。送り直す前に `/positions` を確認してください。
- `20260101` や `2026` のような区切りの無い日付は、タイムスタンプと区別できないので受け付けません。
- **`count`** に指定できるのは 1～1,000,000 です。それより多いデータは、`/rates_range` や `/ticks_range` で期間を分けて取得してください。
- **エラー**の応答は、理由を `detail` に入れた JSON です。
  - `400`・`422`: 指定の誤り（不明な時間足、読めない日時、取引サーバーが不正とした数量・SL・TP など）
  - `404`: シンボルかポジションが見つからない
  - `409`: そのポジションは決済の処理中
  - `503`: 端末に接続していない。取引は送っていない
  - `500`: そのほか（休場中などの理由による拒否や、結果の分からない取引を含む）
  - 1.9.0 より後の変更: 以前は、`422` と読めない日時を除き、すべて `500` でした。

### ティックデータについて (v1.5.0~)

履歴ティックデータ機能では、以下のフラグを使用してティックの種類を指定できます:

| フラグ | 説明 |
|--------|------|
| `ALL` | すべてのティック |
| `INFO` | Bid/Askの変更を含むティック |
| `TRADE` | Last/Volumeの変更を含むティック（実約定） |

レスポンスには以下のフィールドが含まれます:
- `time`: 秒単位のタイムスタンプ (UTC)
- `time_msc`: ミリ秒単位のタイムスタンプ（高精度、UTC）
- `bid`, `ask`, `last`, `volume`: 価格・出来高情報
- `flags`: ティック変更フラグ

## セキュリティ

この API を使うと口座で取引できるので、接続できる相手を絞ってください。

- クライアントも同じマシンで動かすなら、`--host 127.0.0.1` を付けてサーバーを起動します。
- ほかのマシンから使うなら、`--api-key` か環境変数 `MT5_BRIDGE_API_KEY` で API キーを設定します。クライアントはキーを `X-API-Key` ヘッダーで送り、キーの無い要求には `401` を返します。コマンドラインは同じマシンのほかの利用者から見えることがあるので、環境変数のほうが安全です。
- 通信は暗号化されていない HTTP なので、通信を盗み見できる相手にはキーも見えます。ポートをインターネットに公開せず、VPN や SSH のトンネルを使ってください。
- 別のサイトの Web ページから送られた注文（`Origin` が別のサイトの要求）は、キーの有無にかかわらず `403` で拒否します。プログラムからの要求には `Origin` が付かないので、影響はありません。
- API キーを設定すると、ブラウザから `/docs` の対話的なドキュメントを開けなくなります。

## 構成
- `mt5_bridge/main.py`: CLIエントリポイントおよびFastAPIサーバー定義。
- `mt5_bridge/mt5_handler.py`: MetaTrader5パッケージのラッパー（条件付きインポートにより非Windows環境でもエラーになりません）。
- `mt5_bridge/client.py`: HTTPクライアントの実装。

## MCP (Copilot CLI) 連携
- 目的: MT5 Bridge APIをCopilot CLI (MCP) として公開します。
- 実行方法:
  - `python mt5_bridge/mcp_server.py --api-base http://localhost:8000`
- サーバーに API キーを設定した場合は、MCP サーバーにも環境変数 `MT5_BRIDGE_API_KEY` を設定します。
- `--http` を付けると、すべてのネットワークインターフェース (`0.0.0.0:8001`) で待ち受けます。MCP サーバー自体には認証が無いので、`--host 127.0.0.1` を付けてください。

## サポート・寄付
- <a href="https://github.com/sponsors/akivajp" style="vertical-align: middle;"><img src="https://github.githubassets.com/assets/GitHub-Mark-ea2971cee799.png" alt="GitHub Sponsors" height="32" /></a> GitHub Sponsors: [https://github.com/sponsors/akivajp](https://github.com/sponsors/akivajp)
- <a href="https://buymeacoffee.com/akivajp" style="vertical-align: middle;"><img src="https://github.githubassets.com/assets/buy_me_a_coffee-63ed78263f6e.svg" alt="Buy Me a Coffee" height="32" /></a> Buy Me a Coffee: [https://buymeacoffee.com/akivajp](https://buymeacoffee.com/akivajp)

上記以外の支援方法を希望される場合は Issue や Discussions でご相談ください。
少額の寄付・サポートはいつでも大歓迎です。お気持ちだけでも大きな励みになります。

## ライセンス
本プロジェクトは MIT License の下で提供されます。詳細は `LICENSE` を参照してください。
