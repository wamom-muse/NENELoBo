# ガチャデバッグBot

Bumpガチャの実プロセカ連動（開催中ガチャ選択・シール天井・収集率・カケラ変換）を、
本番Botとは別の最小Botで試すための構成。本番の状態ファイルやassetsには触らない。

## セットアップ

1. [Discord開発者ポータル](https://discord.com/developers/applications)でデバッグ用Botを新規作成する（本番Botとは別）。
   - Bot設定で **Message Content Intent** を有効にする（`!gacha` コマンドを読むため）。
   - OAuth2 URL Generator で `bot` スコープ＋「メッセージを送信」「メッセージ履歴を読む」権限の招待URLを作り、テスト用サーバーへ招待する。
2. 設定ファイルを用意してトークンを入れる。

   ```sh
   cp .env.gacha-debug.example .env.gacha-debug
   # .env.gacha-debug の DISCORD_TOKEN= にデバッグ用Botのトークンを書く
   ```

3. 起動する。

   ```sh
   docker compose -f docker-compose.gacha-debug.yml up -d --build
   docker compose -f docker-compose.gacha-debug.yml logs -f
   ```

   `assetdata-downloader` がマスターデータを取得して `./gacha-debug-assets/gacha-catalog.json` を生成する。
   初回は楽曲データやジャケット画像の取得も走るので、カタログ生成まで数分かかることがある。
   カタログが無い・古い間は簡易抽選にフォールバックする（シールは付かない）。

## コマンド

| コマンド | 内容 |
| --- | --- |
| `!gacha` | Bump1回分（10連）をシミュレーション |
| `!gacha <N>` | N回連続（上限30回。1回分は1投稿にまとまり、カードが1枚ずつ編集で開示されるため1回約10秒かかる） |
| `!gacha list` | 開催中ガチャを優先順位順に表示し、次に引くガチャを示す（フェス限定＞バースデー＞新規限定＞復刻限定＞新規恒常＞その他。同レベルが複数あれば順番に引く。バースデーは最新版→メモリーズの順） |
| `!gacha reset` | デバッグ用状態（所持・シール・累計）を初期化 |
| `!gacha help` | ヘルプ |

`.env.gacha-debug` に `GACHA_DEBUG_CHANNEL_ID` を書くと、そのチャンネル以外では反応しない。

絵文字は `.env.gacha-debug` で任意に設定できる（未設定ならテキスト表示）。
星レアリティ用の `EMOJI_STAR1`〜`EMOJI_STAR4`・`EMOJI_BIRTHDAY`（バースデーは `EMOJI_STAR4` が設定されていればそちらで表示）のほか、
想いのカケラ `EMOJI_FRAGMENT`、純結晶 `EMOJI_CRYSTAL`、
ガチャシール券（緑）`EMOJI_TICKET_NORMAL`、ガチャシール券（ピンク）`EMOJI_TICKET_LIMITED`、
開示前の伏せ字 `EMOJI_MASKED`（未設定なら❓）がある。
カスタム絵文字は `<:名前:ID>` 形式で書く。本番Botの `.env` にも同じ変数名で設定できる。

## 状態と安全装置

- 状態ファイルは `./gacha-debug-data/`、カタログは `./gacha-debug-assets/` に置かれ、本番とは分離されている。
- Botは `GACHA_DEBUG=1` と `BUMP_DATA_DIR` の明示設定が無いと起動を拒否する（本番Botとの取り違え・本番データ誤操作の防止）。compose経由なら自動で設定される。
- `.env.gacha-debug` と上記2ディレクトリは `.gitignore` 済み。

## 片付け

```sh
docker compose -f docker-compose.gacha-debug.yml down
# 状態も消す場合
rm -rf gacha-debug-data gacha-debug-assets
```
