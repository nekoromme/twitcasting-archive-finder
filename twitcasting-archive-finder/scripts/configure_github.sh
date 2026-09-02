#!/usr/bin/env bash
set -euo pipefail

sheet_id="1N_qDpt-NYLkTR09IAKIrOQcYZfWXA8Tn1cYhAN5m1ns"
sheet_url="https://docs.google.com/spreadsheets/d/${sheet_id}/edit"

if ! command -v gh >/dev/null 2>&1; then
  echo "GitHub CLI (gh) が必要です: https://cli.github.com/" >&2
  exit 1
fi
gh auth status >/dev/null

read -r -p "GoogleサービスアカウントJSONのファイルパス: " service_account_file
if [[ ! -f "$service_account_file" ]]; then
  echo "ファイルが見つかりません: $service_account_file" >&2
  exit 1
fi
read -r -p "TwitCasting ClientID: " twitcast_client_id
read -r -s -p "TwitCasting ClientSecret: " twitcast_client_secret
echo
read -r -p "Common Crawl User-Agentの連絡先メール: " contact_email

service_account_json=$(<"$service_account_file")
service_account_email=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["client_email"])' "$service_account_file")

gh variable set GOOGLE_SHEET_ID --body "$sheet_id"
gh variable set COMMONCRAWL_USER_AGENT --body "TwitCastingArchiveFinder/0.1 (contact: ${contact_email})"
printf '%s' "$service_account_json" | gh secret set GOOGLE_SERVICE_ACCOUNT_JSON
printf '%s' "$twitcast_client_id" | gh secret set TWITCAST_CLIENT_ID
printf '%s' "$twitcast_client_secret" | gh secret set TWITCAST_CLIENT_SECRET

unset service_account_json twitcast_client_id twitcast_client_secret

echo
echo "GitHub側の登録は完了。最後に1回だけ、次を編集者としてシートへ共有してください。"
echo "  ${service_account_email}"
echo "  ${sheet_url}"
echo "共有後、GitHub Actionsで dry_run=true の手動実行をしてください。"

