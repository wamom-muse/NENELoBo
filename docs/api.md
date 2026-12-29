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

## 認証（運用者キーとユーザーキー）

キーは2種類ある。どちらも `X-API-Key: <キー>` または
`Authorization: Bearer <キー>` ヘッダーで提示する。

| 種類 | 取得方法 | レート制限 | 優先度 | debug |
|---|---|---|---|---|
| 運用者キー | サーバーの `.env` の `OCR_API_KEY` | なし | `X-Nenelobo-Source: bot` のとき高優先 | 可 |
| ユーザーキー | ダッシュボードで発行（`nlo_` プレフィックス） | あり（下記） | 常に低優先 | 不可 |

**認証が必須になる条件**: `OCR_API_KEY` が設定されている場合、または
ユーザーキーが1つでも発行されている場合。どちらも無ければ従来通り
認証なし（後方互換）。失効済み・存在しない `nlo_` キーは、認証なし
運用でも `401` になる。

- 不一致・未提示は `401 {"error": "...", "code": "unauthorized"}`
- `GET /` と `GET /healthz` は認証なし（状態とキュー件数のみのため）

### ユーザーキーの取得方法

1. ダッシュボード（https://nenelobo.wamom.f5.si ）に Discord でログイン
2. 「公開APIキー」カードで名前ラベル（任意）を付けて発行する
   （1ユーザーあたり3つまで）
3. 平文キーは発行時に一度だけ表示される。コピーして保管すること
   （サーバー側はハッシュのみ保存するため再表示できない）
4. 失効は同じカードから。失効は即時に反映される

### ユーザーキーのレート制限

重い `POST /ocr` のみに掛かる（`POST /render-card` は認証だけ通る。
単体 bot-mini が OCR 直後に描画を呼ぶため）。

| 項目 | 既定値 | 環境変数 |
|---|---|---|
| 同時実行数 | 1 | （固定） |
| 最小間隔 | 15秒 | `OCR_USER_KEY_MIN_INTERVAL_SECONDS` |
| 1日上限 | 200回 | `OCR_USER_KEY_DAILY_LIMIT` |

超過時は `429` で、本文に `code`
（`rate_limited_concurrent` / `rate_limited_interval` /
`rate_limited_daily`）と `retry_after`（秒）、`Retry-After` ヘッダーが
付く。クライアントは `retry_after` 秒待ってから再試行すること。
キュー満杯・待ち時間超過で実行されなかった分は回数に数えない。

### 運用者キーの有効化手順（管理者向け）

ユーザーキーの発行を始める前に、必ず運用者キーを設定すること。
キーを1つでも発行した時点で認証必須になるため、運用者キーが無いと
内部 bot / bot-mini / labeling-app が 401 で止まる。

1. サーバーの `.env` に `OCR_API_KEY` を設定する
   （生成例: `openssl rand -hex 32`）。
2. `bash ./update.sh bot bot-mini python-result-calc labeling-app dashboard`
   で一括反映する。内部クライアントは同じ `.env` を読んで自動で
   `X-API-Key` ヘッダーを付ける。
3. 単体 bot-mini を公開URLで使う場合は、その `.env` の `OCR_API_KEY`
   に運用者キーか、ダッシュボードで発行した自分のユーザーキーを入れる。

## 制限

| 項目 | 既定値 | 環境変数 |
|---|---|---|
| アップロードサイズ | 10MB | `OCR_MAX_UPLOAD_MB` |
| デコード後ピクセル数 | 40,000,000 | `OCR_MAX_PIXELS` |
| OCR 同時実行数 | 初期2・自動調整1〜3 | 下記参照 |
| OCR 待ち行列 | 20 | `OCR_QUEUE_MAX` |
| 低優先の昇格待ち | 60秒 | `OCR_AGING_SECONDS` |
| キュー待ち上限 | 110秒 | `OCR_QUEUE_WAIT_SECONDS` |

- 対応形式は PNG / JPEG / WebP（MIME チェック＋実デコード確認）。
- 待ち行列が満杯なら `429`（`code: "queue_full"`、Retry-After 付き）、
  待ち時間超過なら `503`（`code: "queue_timeout"`）。どちらも
  `{"error": "busy", "message": "...", "queue": {...}}` 形式。
- 深夜メンテ枠（既定 03:00-06:00 JST、`NIGHTLY_MAINTENANCE_START` /
  `NIGHTLY_MAINTENANCE_END` の `HH:MM` 形式で分精度に変更可。
  旧 `*_START_HOUR` / `*_END_HOUR` も使えるが `HH:MM` が優先）では、
  busy 応答とキュー待ちが
  長かった成功応答に表示用文面 `maintenance_wait_message` が付く。
  `GET /healthz` の `maintenance.in_window` / `wait_message` でも確認できる。
- 同時実行数は処理時間を見て自動調整される（初期2、範囲1〜3）。
  人数で正規化した処理時間が単独実行時の基準より大きく伸びたら
  上限を下げ、余裕が続いて待ち行列があるときだけ上げる。
  メモリ空きが閾値を下回ると最小値に強制される。現在の上限と
  直近処理時間は `GET /healthz` の `queue` で確認できる。
  調整用環境変数: `OCR_ADAPTIVE_CONCURRENCY`（0で固定動作。
  その場合の同時数は `OCR_MAX_CONCURRENT` になる）、
  `OCR_MIN_CONCURRENT`（既定1）、`OCR_INITIAL_CONCURRENT`（既定2）、
  `OCR_MAX_CONCURRENT`（自動調整の上限、既定3）、
  `OCR_MEM_AVAILABLE_MIN_MB`（既定2048）。
- 優先度: 運用者キーで認証され、かつ `X-Nenelobo-Source: bot` の
  リクエストだけを優先し、それ以外（bot-mini / labeling-app /
  ユーザーキー / 匿名）は後回し。ユーザーキーと匿名はヘッダーを
  詐称しても優先度は上がらない。低優先も昇格待ち秒数を過ぎれば
  同格になる。

## POST /ocr

リザルト画像を認識する。処理は重く、実測で数十秒かかることがある
（5人マルチ実例で約37秒）。クライアントのタイムアウトは120秒以上を
推奨。

リクエスト: `multipart/form-data`

| フィールド | 必須 | 説明 |
|---|---|---|
| `image` | ○ | リザルト画像（PNG / JPEG / WebP、10MB以下） |
| `debug` | - | `1` で debug 出力を要求（下記条件あり） |
| `trace` | - | `1` で運用者専用チューニングトレースを要求（下記条件あり） |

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
| `custom_chart_suspected` | bool | カスタム譜面の疑いがあるときだけ `true`（その曲に無い難易度表示、または判定合計が公式総ノーツ数と不一致）。難易度表示がマスターデータに無い場合は総ノーツ数補正を無効化し、表示通りの難易度と判定数を返す |
| `chart_type` | string | `official` / `custom` / `unknown`。難易度ピル内左端の創作譜面ロゴ（主判定）と下部クリエイト譜面バー（副判定）の画像検知。ピルが見つかりロゴ無しなら `official`、どちらも判定できなければ `unknown`。各 player 行とレスポンス直下の両方に付く（通常・対戦・ぼけフォールバック・マルチ共通） |
| `chart_type_reasons` | string[] | 判定根拠。`difficulty_logo`（ピル内ロゴ）/ `bottom_indicator`（下部バー）/ `difficulty_pill_no_logo`（ピル有り・ロゴ無し）/ `total_notes_mismatch`（総ノーツ数不一致の疑い。`custom_chart_suspected` の行のみ） |
| `custom_chart_confirmed` | bool | 創作譜面マーカーで確定したときだけ `true`。総ノーツ数不一致の疑い（`custom_chart_suspected`）だけでは `false` のまま |
| `error` | string | 認識失敗行のみ。`ocr_result`（生の OCR テキスト配列）も付く |

レベル（楽曲Lv）は返さない。必要な場合は曲名×難易度から
マスターデータで引くこと（後述の変更履歴参照）。

認識できなかった場合は HTTP 200 のまま `results` が空配列、または
`error` 付きの行が返る。HTTP エラーは入力不正・混雑・認証のみ。

### debug 出力

`debug=1` を付けると、成功時に `debug_image_base64`（ラベル位置の
注釈画像）と `debug_summary`、失敗行に `crop_image_base64` /
`preprocessed_image_base64` が追加される。

本番露出を抑えるため、debug は運用者キーのリクエストでのみ有効で、
それ以外では無視されて通常レスポンスが返る。ユーザーキーでは常に
無効。`OCR_ALLOW_DEBUG=1` の明示許可は認証なし運用（匿名）向け。

### tuning trace 出力（運用者専用）

`trace=1` を付けると、認識チューニング用の候補・領域・閾値・失敗理由を
`trace` フィールドで返す。ただし有効になるのは、運用者キーで認証され、
かつサーバー側で `OCR_ALLOW_TRACE=1` が明示されている場合だけ。
公開APIのユーザーキー、匿名、単体 bot-mini の通常経路では、
`trace=1` や `X-Nenelobo-Source` を付けても無視されて通常レスポンスが
返る。debug と違い、認証なし運用向けの匿名許可はない。

トレースにはプレイヤー名、名前切り抜き、Discord ID、秘密情報を含めない。
曲情報ブロックのOCRトークン、ジャケット候補、曲名候補、難易度候補、
PERFECT/MISS領域、判定数候補、最終仲裁、段階別所要時間、コード版・
マスターデータ版・設定ハッシュを含む。候補数には上限があり、切り捨ては
`truncation` に明示される。

段階別所要時間は `timings_ms`（同名段階は蓄積、入れ子は内訳）と
`performance` に入る。`performance` にはキュー待ち
（`queue_wait_ms`）、画像デコード（`image_decode_ms`）、実行時間、
最上位段階の合計と未分類残差（`residual_ms`）、レイアウト種別
（normal／portrait／multi／versus／no_result）、人数、reader／用途別の
OCR呼び出し回数・時間・入力ピクセル数、フォールバックの発火・採用、
ラベル検出再試行の試行ごとの記録（`label_retry_attempts`。試行index・
所要ms・位置件数だけ）が入る。曲名・OCRテキスト本文・プレイヤー名・
識別子は計測項目に含めない。
計測は trace 有効時だけ行い、公開API・ユーザーキー経路の応答には出ない。
集計は labeling-app の `trace_analyze.py` が段階ごとに件数・中央値・
p90・p95・最大・合計・実行時間に占める割合・発火率・寄与
（発火率×中央値）を出し、レイアウト別・人数別・split別
（dev／validation／dev+validation）に分ける。test は holdout のため
件数と総時間だけを表示し、旧トレースの計測欠測は absent として数える。

速度計測として読む場合は、同時実行数の自動調整とリプレイ並行数の
影響を避けるため、収集時だけ `.env` に
`OCR_ADAPTIVE_CONCURRENCY=0` と `OCR_MAX_CONCURRENT=1` を設定して
result-calc を再作成し、リプレイも `--concurrency 1` で回すこと。
収集後は元の設定へ戻す。

通常の収集は labeling-app のリプレイから明示保存する。上限・層別・
dry-run・再開が使えるので、全件リプレイではなくまず20件スモーク、
次に300件層別収集の順が安全である。`--manifest` 指定時は Phase 0 の
評価代表だけが候補になり、対応するラベル付き画像が無い代表件数も表示される。

```bash
# .env に OCR_ALLOW_TRACE=1 を追加し、result-calc を再作成した後
# bash ./update.sh python-result-calc

# 20件スモーク（dry-run → 本実行）
docker compose -f docker-compose.prod.yml exec labeling-app \
  python evaluate.py --replay --limit 20 --stratified --seed 20261223 \
  --manifest /app/data/labeling/tuning/phase0/manifest.json \
  --trace-output /app/data/labeling/tuning/traces-smoke.jsonl --dry-run
docker compose -f docker-compose.prod.yml exec labeling-app \
  python evaluate.py --replay --limit 20 --stratified --seed 20261223 \
  --manifest /app/data/labeling/tuning/phase0/manifest.json \
  --trace-output /app/data/labeling/tuning/traces-smoke.jsonl

# 300件層別収集（dry-run → 本実行）
docker compose -f docker-compose.prod.yml exec labeling-app \
  python evaluate.py --replay --limit 300 --stratified --seed 20261223 \
  --manifest /app/data/labeling/tuning/phase0/manifest.json \
  --trace-output /app/data/labeling/tuning/traces-300.jsonl \
  --concurrency 2 --dry-run
docker compose -f docker-compose.prod.yml exec labeling-app \
  python evaluate.py --replay --limit 300 --stratified --seed 20261223 \
  --manifest /app/data/labeling/tuning/phase0/manifest.json \
  --trace-output /app/data/labeling/tuning/traces-300.jsonl \
  --concurrency 2
```

`--concurrency` は1〜3（既定1）。result-calcの適応同時実行数1〜3に
合わせ、labeling-appは低優先sourceとして送る。

トレースJSONLは1件ごとに追記される。中断後は同じコマンドを再実行すると
収録済み `image_id` をスキップして再開する。既存ファイルの上書きは
`--overwrite-trace` を明示した場合だけ行う。

保存は明示指定時だけ行い、常時保存はしない。収集が終わったら
`.env` から `OCR_ALLOW_TRACE` を外して result-calc を再作成すること
（`bash ./update.sh python-result-calc`）。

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
- 曲名の横には、その曲だけに現れる読みの断片（first_phrase）が
  薄い文字で表示される。描画側が曲名から引くので送らなくてよい。
  `first_phrase` 文字列を送るとその文字列を優先し、空文字列で
  非表示にできる。曲名が長い等で入らない場合は自動で省略される
- レスポンス: `200 image/png`。不正な payload は `400`

## GET /healthz

```json
{
  "status": "ok",
  "api_version": "1",
  "queue": {
    "running": 0, "waiting_high": 0, "waiting_low": 0,
    "max_concurrent": 2, "max_waiting": 20,
    "adaptive": {
      "enabled": true, "limit": 2, "effective_limit": 2,
      "min_concurrent": 1, "limit_max": 3,
      "baseline_seconds": 7.1, "recent_seconds": 9.8,
      "stretch": 1.38, "memory_forced": false,
      "mem_available_mb": 22000, "completed_total": 123
    }
  }
}
```

`queue.max_concurrent` は現在の同時実行上限（自動調整で変動）。
`queue.adaptive` に調整状態（基準・直近の正規化処理時間、その比
`stretch`、メモリ強制の有無）が出る。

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
| 429 | `rate_limited_concurrent` / `rate_limited_interval` / `rate_limited_daily` | ユーザーキーのレート制限超過（Retry-After 付き） |
| 500 | `internal_error` | 処理中の例外 |
| 503 | `queue_timeout` | OCR キューの待ち時間超過（Retry-After 付き） |

## 変更履歴（直近の破壊的変更を含む）

- 2026-12-17（同時実行数の自動調整）:
  - OCR 同時実行数が固定2から自動調整（初期2、範囲1〜3）に変更。
    `GET /healthz` の `queue` に `adaptive` 状態を追加（追加のみ）。
    `OCR_MAX_CONCURRENT` の意味が「固定値」から「自動調整の上限
    （既定3）」に変わった。従来の固定2に戻す場合は
    `OCR_ADAPTIVE_CONCURRENCY=0` と `OCR_MAX_CONCURRENT=2` を設定
- 2026-12-17（api_version "1" として明文化）:
  - レスポンスに `api_version` を追加（追加のみ、互換あり）
  - 任意の APIキー認証（`OCR_API_KEY`）を追加
  - ダッシュボード発行のユーザーキー（`nlo_`）を追加。キー別
    レート制限（同時1・15秒間隔・1日200回）と低優先が付き、
    発行済みキーが1つでもあると認証必須になる。debug は
    運用者キーのみに制限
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
