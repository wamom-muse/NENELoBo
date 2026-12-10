#!/usr/bin/env bash
# NENELoBo-live 更新スクリプト
#
# 使い方:
#   ./update.sh              全サービスを更新
#   ./update.sh bot          指定したサービスだけ更新
#
# やっていること:
#   1. git pull で compose の変更を取り込む（失敗しても警告だけで続行）
#   2. docker compose pull で新しいイメージを取得
#   3. docker compose up -d で差分のあるサービスを再作成
#   4. ps で状態を表示
set -euo pipefail

cd "$(dirname "$0")"
COMPOSE_FILE="docker-compose.prod.yml"

echo "== git pull =="
git pull --ff-only || echo "WARN: git pull に失敗しました。compose に変更がない場合はこのまま続行して問題ありません"

echo "== docker compose pull =="
docker compose -f "$COMPOSE_FILE" pull "$@"

echo "== docker compose up -d =="
docker compose -f "$COMPOSE_FILE" up -d "$@"

echo "== 状態 =="
docker compose -f "$COMPOSE_FILE" ps

echo "更新完了"
