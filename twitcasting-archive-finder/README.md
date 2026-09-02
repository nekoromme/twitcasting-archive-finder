# TwitCasting archive finder

Common CrawlのURL索引を少しずつ読み、見つけた録画IDをTwitCasting公式APIで確認し、新しい配信者だけをGoogle Sheetsへ追記する定期実行一式です。

## 動作方針

- Common Crawlは1回につき圧縮インデックス1ブロック (`pageSize=1`) だけ。並列アクセスなし。
- 429/503では即停止し、次回へ回す。候補が10,000件に達したらCommon Crawl探索を止め、API確認を先に消化。
- TwitCasting APIは既定3.5秒間隔、1回最大150件（約17件/分）。公式上限60件/60秒よりかなり低速。
- `配信者一覧` は新規行の追記のみ。既存行は更新しない。
- `続き位置` と `確認状態` は新規行では空白。以後botは触らない。
- 配信者は公式APIの変更されにくい数値IDで重複排除。シートには見やすいscreen IDを表示。
- Discordは任意。成功や発見は通知せず、致命的な停止だけ通知。

## 最初の一度だけ必要な設定

GitHubへこの一式を置いた後、`./scripts/configure_github.sh` を実行すると、Secrets/Variablesは対話式でまとめて登録できます。鍵やClientSecretは画面へ表示しません。

1. TwitCastingのアプリケーション登録で `ClientID` と `ClientSecret` を取得する。
2. Google Cloudでサービスアカウントを1つ作り、Google Sheets APIを有効にしてJSON鍵を発行する。
3. 対象スプレッドシートを、そのJSON内の `client_email` へ「編集者」として共有する。
4. GitHubリポジトリの Settings → Secrets and variables → Actions に以下を登録する。

| 種別 | 名前 | 内容 |
| --- | --- | --- |
| Variable | `GOOGLE_SHEET_ID` | URLの `/d/` と次の `/` の間 |
| Secret | `GOOGLE_SERVICE_ACCOUNT_JSON` | JSON鍵の全文 |
| Secret | `TWITCAST_CLIENT_ID` | TwitCasting ClientID |
| Secret | `TWITCAST_CLIENT_SECRET` | TwitCasting ClientSecret |
| Variable | `COMMONCRAWL_USER_AGENT` | 例: `TwitCastingArchiveFinder/0.1 (contact: your-email@example.com)` |
| Secret（任意） | `DISCORD_WEBHOOK_URL` | 致命的な停止だけ通知 |

設定後、Actionsの `TwitCasting archive finder` を `dry_run=true` で一度手動実行し、成功したら通常実行してください。以後は毎日04:17と16:17（JST）に自動実行されます。

## ローカルテスト

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e . pytest
pytest -q
```

## シートの列

`配信日 / 配信者名 / タイトル(URL) / 続き位置 / 動画の長さ / 追加日 / 配信者ID / 確認状態`

確認状態は `○` / `◎` の選択式です。空白へ戻すときはセルを選んでDelete。Google Sheets標準機能だけで安定して使えるため、Apps Scriptの権限承認や誤発火がありません。
