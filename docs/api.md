# 公開API（python-result-calc）仕様

プロジェクトセカイのリザルト画像を認識する API。実体は
`python-result-calc` サービス（Flask、ポート 53744）で、公開URLは
`https://nenelobo-calc.wamom.f5.si`（Cloudflare Tunnel → ホストの
:80 リバースプロキシ → コンテナ :53744）。

内部利用者（bot / bot-mini / labeling-app）は botnet 内の
`http://python-result-calc:53744` を直接叩く。単体起動の bot-mini
（`bot-mini/docker-compose.yml`）だけが公開URL経由で使う。

> 注意: 2026-12-17 時点で、公開経路の :80 プロキシは GET を
> `405 {"error": "Method Not Allowed"}` で遮断している（POST は通過）。
> そのため公開URLでは `GET /` と `GET /healthz` はまだ使えない。
> プロキシ側で GET（少なくとも `/` と `/healthz`）を許可すると使える
> ようになる。内部URLではどちらも使える。

## エンドポイント一覧

| メソッド | パス | 認証 | 説明 |
|---|---|---|---|
| GET | `/` | 不要 | サービス情報とエンドポイント一覧 |
| GET | `/healthz` | 不要 | 疎通確認と OCR キューの状態 |
| POST | `/ocr` | 条件付き | リザルト画像の認識 |
| POST | `/render-card` | 条件付き | 認識結果の画像カード描画（PNG） |

## 認証（任意・環境変数で有効化）

環境変数 `OCR_API_KEY` が設定されている場合のみ、`POST /ocr` と
`POST /render-card` に APIキーが必須になる。未設定なら従来通り
認証なし（後方互換）。

- ヘッダー: `X-API-Key: <キー>` または `Authorization: Bearer <キー>`
- 不一致・未提示は `401 {"error": "...", "code": "unauthorized"}`
- `GET /` と `GET /healthz` は認証なし（状態とキュー件数のみのため）

有効化手順:

1. サーバーの `.env` に `OCR_API_KEY=<ランダムな長い文字列>` を追加
   （生成例: `openssl rand -hex 32`）。
2. `bash ./update.sh bot bot-mini python-result-calc labeling-app`
   で反映する。bot / bot-mini / labeling-app は同じ `.env` を読んで
   自動で `X-API-Key` ヘッダーを付ける。
3. 単体 bot-mini を公開URLで使う場合は、その `.env` にも同じ
   `OCR_API_KEY` を入れる。

## 制限

| 項目 | 既定値 | 環境変数 |
|---|---|---|
| アップロードサイズ | 10MB | `OCR_MAX_UPLOAD_MB` |
| デコード後ピクセル数 | 40,000,000 | `OCR_MAX_PIXELS` |
| OCR 同時実行数 | 2 | `OCR_MAX_CONCURRENT` |
| OCR 待ち行列 | 20 | `OCR_QUEUE_MAX` |
| 低優先の昇格待ち | 60秒 | `OCR_AGING_SECONDS` |
| キュー待ち上限 | 110秒 | `OCR_QUEUE_WAIT_SECONDS` |

- 対応形式は PNG / JPEG / WebP（MIME チェック＋実デコード確認）。
- 待ち行列が満杯なら `429`（`code: "queue_full"`、Retry-After 付き）、
  待ち時間超過なら `503`（`code: "queue_timeout"`）。どちらも
  `{"error": "busy", "message": "...", "queue": {...}}` 形式。
- 優先度: `X-Nenelobo-Source: bot` のリクエストを優先し、それ以外
  （bot-mini / labeling-app / 公開API経由）は後回し。低優先も
  昇格待ち秒数を過ぎれば同格になる。ヘッダーは自己申告なので、
  認証を有効化しない限り誰でも `bot` を名乗れる点に注意。

## POST /ocr

リザルト画像を認識する。処理は重く、実測で数十秒かかることがある
（5人マルチ実例で約37秒）。クライアントのタイムアウトは120秒以上を
推奨。

リクエスト: `multipart/form-data`

| フィールド | 必須 | 説明 |
|---|---|---|
| `image` | ○ | リザルト画像（PNG / JPEG / WebP、10MB以下） |
| `debug` | - | `1` で debug 出力を要求（下記条件あり） |

```bash
curl -F "image=@result.png" https://nenelobo-calc.wamom.f5.si/ocr
# 認証有効時
curl -H "X-API-Key: $OCR_API_KEY" -F "image=@result.png" \
  https://nenelobo-calc.wamom.f5.si/ocr
```

### レスポンス（200）

```json
{
  "api_version": "1",
  "results": [
    {
      "player": 1,
      "song_title": "Calc.",
      "song_difficulty": "MASTER",
      "perfect": 1294,
      "great": 1,
      "good": 0,
      "bad": 0,
      "miss": 0,
      "score": 3884
    }
  ]
}
```

`results` はプレイヤーごとの配列（ソロ・対戦は1件、マルチは人数分、
左から順）。メドレーは曲ごとに画像を分けて複数回呼ぶ（API側に
メドレー専用エンドポイントはない）。

| フィールド | 型 | 説明 |
|---|---|---|
| `player` | int | 左からの順番（1始まり） |
| `song_title` | string \| null | 曲名。特定できなければ null |
| `song_difficulty` | string \| null | `EASY`〜`APPEND`。**プレイヤーごと**に判定合計（総ノーツ数）から逆引き。切断・逆引き不能は null |
| `perfect`〜`miss` | int | 判定カウント |
| `score` | int | `perfect*3 + great*2 + good` |
| `name` | string | マルチのみ。プレイヤー名の OCR 結果（記号名は崩れることがある。読めなければフィールド自体なし） |
| `name_image_base64` | string | マルチのみ。名前領域の切り抜き PNG（base64）。目視確認用 |
| `disconnected` | bool | 切断プレイヤー（判定全0）のときだけ `true` |
| `counts_corrected` | bool | 総ノーツ数制約で判定カウントを補正したときだけ `true` |
| `error` | string | 認識失敗行のみ。`ocr_result`（生の OCR テキスト配列）も付く |

レベル（楽曲Lv）は返さない。必要な場合は曲名×難易度から
マスターデータで引くこと（後述の変更履歴参照）。

認識できなかった場合は HTTP 200 のまま `results` が空配列、または
`error` 付きの行が返る。HTTP エラーは入力不正・混雑・認証のみ。

### debug 出力

`debug=1` を付けると、成功時に `debug_image_base64`（ラベル位置の
注釈画像）と `debug_summary`、失敗行に `crop_image_base64` /
`preprocessed_image_base64` が追加される。

本番露出を抑えるため、debug は次のどちらかの場合のみ有効で、
それ以外では無視されて通常レスポンスが返る。

- サーバー側で `OCR_ALLOW_DEBUG=1` が設定されている
- APIキー認証が有効で、正しいキーが提示されている

## POST /render-card

認識結果を画像カード（1280×720 PNG）に描画する。

リクエスト: `application/json`

```json
{
  "type": "single",
  "rate_mode": "100",
  "players": [
    {
      "name": "Player_1",
      "song_title": "Calc.",
      "song_difficulty": "MASTER",
      "perfect": 1294, "great": 1, "good": 0, "bad": 0, "miss": 0,
      "score": 3884
    }
  ]
}
```

- `type`: `single`（1人）/ `team`（マルチ）/ `medley`（曲ごとの配列）
- `rate_mode`: `"100"`（既定）/ `"101"`（最大101%表示）
- `players`: 1〜10件。`name` は team のみ（省略可）、`score` は
  省略時に判定から計算。レベルは送らない（描画側がマスターデータで
  引く。旧 payload の `song_level` は無視される）
- レスポンス: `200 image/png`。不正な payload は `400`

## GET /healthz

```json
{
  "status": "ok",
  "api_version": "1",
  "queue": {"running": 0, "waiting_high": 0, "waiting_low": 0}
}
```

## エラー形式

```json
{"error": "説明", "code": "機械可読コード", "api_version": "1"}
```

| HTTP | code | 条件 |
|---|---|---|
| 400 | `no_image` | `image` フィールドなし |
| 400 | `invalid_file_type` | PNG / JPEG / WebP 以外 |
| 400 | `decode_failed` | 画像としてデコードできない |
| 400 | `invalid_json` / `invalid_payload` | /render-card の入力不正 |
| 401 | `unauthorized` | APIキー未提示・不一致（認証有効時） |
| 404 | `not_found` | 未知のパス |
| 405 | `method_not_allowed` | メソッド違い |
| 413 | `file_too_large` / `image_too_large` / `payload_too_large` | サイズ・ピクセル数上限超過 |
| 429 | `queue_full` | OCR 待ち行列が満杯（Retry-After 付き） |
| 500 | `internal_error` | 処理中の例外 |
| 503 | `queue_timeout` | OCR キューの待ち時間超過（Retry-After 付き） |

## 変更履歴（直近の破壊的変更を含む）

- 2026-12-17（api_version "1" として明文化）:
  - レスポンスに `api_version` を追加（追加のみ、互換あり）
  - 任意の APIキー認証（`OCR_API_KEY`）を追加
  - `GET /` を追加。エラー応答に `code` を追加し、404/405/413 も
    JSON 形式に統一
  - キュー満杯時のステータスを 503 → 429 に変更（`queue_full`）。
    待ち時間超過は従来通り 503
  - debug 出力を既定で無効化（`OCR_ALLOW_DEBUG=1` または認証済み
    リクエストでのみ有効）
  - アップロードの実バイト数チェックとピクセル数上限を追加
    （従来は content_length 依存で、欠けると素通りしていた）
- 2026-12-16（PR #54〜#58）:
  - **破壊的**: レベル認識・保存を廃止。レスポンスから
    `song_level` が消えた（PR #55）。レベルは曲名×難易度から引く
  - **破壊的**: マルチの難易度が「画面上部ラベルを全員にコピー」から
    「プレイヤーごとに総ノーツ数で逆引き」に変更（PR #55）。
    逆引きできないプレイヤーは `song_difficulty: null`
  - マルチに `name` / `name_image_base64` / `disconnected` を追加
    （PR #54）。切断プレイヤーは行ごと消えず判定全0で残る
  - 判定カウント誤読の総ノーツ数制約補正を追加。補正時は
    `counts_corrected: true`（PR #57）
  - OCR 優先キューと `GET /healthz` を追加（PR #58）
