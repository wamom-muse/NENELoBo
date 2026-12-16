# 運用メモ（NENELoBo-live）

サーバー本番環境の更新手順。構成の全体像は構造マップ参照。

## 構成

- サーバー上の配置: `~/NENELoBo-live`
- compose はリポジトリの `docker-compose.prod.yml` を使う
- イメージは GitHub Actions が main への push で GHCR にビルド＆push する（`:latest` とコミット sha タグ）
- サーバー側ではビルドしない

## 通常の更新（コードを変えたとき）

1. PR を main にマージし、CI のビルドが終わるのを待つ
2. サーバーで実行:

```bash
cd ~/NENELoBo-live
docker compose -f docker-compose.prod.yml pull
docker compose -f docker-compose.prod.yml up -d
```

3. 確認:

```bash
docker compose -f docker-compose.prod.yml ps
docker compose -f docker-compose.prod.yml logs --tail 50 bot
```

サービスを1つだけ更新したいときは `pull bot` / `up -d bot` のようにサービス名を指定できる。

## compose 自体を変えたとき

リポジトリ側で PR を作ってマージしたあと、サーバーで `git pull` してから通常の更新手順を行う。

## ロールバック

GHCR にはコミット sha タグのイメージも残っている。戻したい版の sha が分かれば、compose の `image:` を `ghcr.io/wamom-question/nenelobo/<service>:<sha>` に書き換えて `up -d` すればその版に戻せる。

## 注意

- labeling-app（:53750）は認証なし。

## 画像カードの掃除（ボタン・状態・メッセージIDの手放し）

ラベル確定から30日経過した1人リザルトと、作成から30日経過した
チーム／メドレーのカードは、101%表示中なら100%に戻したうえで
切替ボタンを外し、カード状態ファイルと .ocr.json のメッセージID記録を
手放す（手放し後はラベル修正のDiscord反映と101%切替はできない）。
未確定のものは対象外。

labeling-app コンテナ内で実行する（既定は dry-run）:

```bash
docker compose -f docker-compose.prod.yml exec labeling-app python cleanup_cards.py            # dry-run
docker compose -f docker-compose.prod.yml exec labeling-app python cleanup_cards.py --execute  # 実行
```

1日1回の定期実行はサーバー側 cron で回す想定（設置は別途）。

## 過去カードの遡り調査・再描画

チーム／メドレーの旧カード（横長化前）は、カード状態ファイルと
候補チャンネルの履歴照合で特定できる分だけ再描画できる。
状態に無い投稿は候補として一覧表示されるだけで自動編集されない。

labeling-app コンテナ内で実行する（既定は dry-run）:

```bash
docker compose -f docker-compose.prod.yml exec labeling-app python scan_old_cards.py            # dry-run（調査と一覧）
docker compose -f docker-compose.prod.yml exec labeling-app python scan_old_cards.py --execute  # 確定マッチ分だけ再描画
```

候補チャンネルは .ocr.json の記録から自動で集める。足りない場合は
`--channel <チャンネルID>`（複数可）か環境変数 `OLD_CARD_CHANNEL_IDS`
（カンマ区切り）で追加する。履歴取得は `--max-pages`（既定3ページ＝
チャンネルごと最大300件）で調整できる。
