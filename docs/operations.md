# 運用メモ（NENELoBo-live）

サーバー本番環境の更新手順。構成の全体像は構造マップ参照。

## 構成

- サーバー上の配置: `~/NENELoBo-live`
- compose はリポジトリの `docker-compose.prod.yml` を使う（サーバー独自の compose は廃止済み）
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

- 旧サーバー独自 compose は `docker-compose.yml.server-bak-20261210` として保管してある（もう使わない）
- labeling-app（:53750）は認証なし。Tailscale / LAN の内側だけで公開すること
