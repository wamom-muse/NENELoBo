# labeling-app

result-calc の評価・学習用の教師データを、人力で入力するための Web アプリ。

## 仕組み

1. Discord にリザルト画像が投稿されると、`bot` が OCR 処理のついでに画像を
   共有ボリュームの `data/labeling/images/` に保存する（`bot/bot.js` の
   `fetchOCRResult` 内。保存に失敗しても OCR 処理は継続する）
2. bot は認識結果も `<画像名>.ocr.json` として並べて保存する
3. このアプリ（http://<サーバー>:53750/）を開くと、未入力の画像が一覧で出る。
   認識結果がある画像は予測値がフォームにあらかじめ入力されていて、
   合っていれば「予測のまま確定」ボタンでそのまま確定できる。
   違っていたら直して通常保存する
4. ラベルは画像と同じフォルダに `<画像名>.json` として保存される。
   ラベルには機械の予測（prediction）と、確定方法（source:
   ocr-confirmed / manual）も一緒に記録されるので、予測と正解を
   突き合わせて項目ごとの正解率を測れる

## リザルト画面ではない画像（対象外）

結果画面ではない画像が混ざっていたら、編集画面の
「リザルトじゃない（対象外）」ボタンで対象外にできる。
ファイルは `data/labeling/discarded/` に移動し、一覧・精度計測・
エクスポートから外れる。削除はされないので、対象外リストの
「戻す」ボタンでいつでも戻せる。

## Discord メッセージへの反映

bot は1人リザルトの返信を送ると、そのメッセージ情報（チャンネルID・
メッセージID）を `<画像名>.ocr.json` の `discord` フィールドに記録する。
labeling-app でラベルを保存すると、そのメッセージ本文がラベルの内容で
編集され、Discord 上の認識結果も修正済みの表示になる。ラベルを消すと
元の予測表示に戻る。

- 対象は1人リザルト形式のみ（複数人・メドレーの統合メッセージは対象外。
  マルチのラベル修正を Discord メッセージへ反映する経路は現行に無い）
- labeling-app に `DISCORD_TOKEN`（compose の env_file 経由）が必要。
  無い環境では反映はスキップされる
- Discord への反映が失敗しても、ラベルの保存自体は成立する
  （画面に失敗が表示される）

## データのエクスポート

```
GET /api/export
```

入力済みラベルを JSON で一括取得できる。評価セットとして result-calc の
正解率計測に使ったり、warmup 用の教師画像に変換したりする想定。

## 精度計測（評価ハーネス）

予測と正解ラベルを突き合わせ、項目別（曲名・難易度・判定数5種・
プレイヤー行・画像単位）の正解率を出す。

- 画面上部の精度パネル: 保存済み予測（投稿時点の OCR 結果）との突き合わせ
- 「現在のコードで再計測（リプレイ）」ボタン: ラベル画像を今の
  result-calc に送り直して計測する。コード改修の前後比較はこちらを使う
- API: `GET /api/evaluate`（保存済み予測）、`POST /api/evaluate/replay`（リプレイ）
- CLI: `python3 evaluate.py [--data-dir DIR] [--replay] [--url URL] [--json]`
  （コンテナ内でも、データディレクトリをコピーした先でも動く）

リプレイは botnet 経由で `http://python-result-calc:53744/ocr` を使う
（環境変数 `RESULT_CALC_URL` で変更可）。

## 認識チューニング Phase 0（データセット固定・ベースライン）

`tuning_report.py` は教師データを読み取り専用で走査し、評価用
マニフェストと保存済み予測のベースラインレポートを生成する。
認識ロジックや教師データ自体は変更しない。

labeling-app コンテナ内での実行例:

```sh
python tuning_report.py \
  --data-dir /app/data/labeling \
  --output-dir /app/data/labeling/tuning/phase0 \
  --assets-dir /app/assets
```

未昇格のバックフィルも含める場合は、取得元ごとに
`--extra-images-dir NAME=PATH` を追加する。

```sh
python tuning_report.py \
  --data-dir /app/data/labeling \
  --output-dir /app/data/labeling/tuning/phase0 \
  --assets-dir /app/assets \
  --extra-images-dir backfill-1=/app/data/backfill/images \
  --extra-images-dir backfill-2=/app/data/backfill-2/images
```

出力は次の3ファイル。

- `manifest.json`: 画像ごとの内容ハッシュ、知覚ハッシュ、重複グループ、
  取得元、投稿日時、寸法、アスペクト比、形式、画面種別、真値人数、
  ラベル状態・品質、分割、対象外理由、マスターデータ有無
- `baseline-report.json`: 機械可読な集計、失敗タグ、件数照合
- `baseline-report.md`: 人が読む集計表

入力は `<data-dir>/images`、`<data-dir>/discarded`、
`<data-dir>/not-result.json` と、各画像の `<画像名>.json`（ラベル）・
`<画像名>.ocr.json`（保存済み予測）。予測の選択と完全一致の定義は
既存の `evaluation.py` と揃える。

### 分割と重複グループ

完全重複（SHA-256）と、512bit知覚ハッシュの距離が既定24以下の
近重複を同じグループにする。評価ではグループ代表を1件だけ数え、
同一グループが `dev` / `validation` / `test` をまたがない。

分割はグループIDと層（時期・アスペクト比・画面種別・取得元）の
ハッシュによる決定的な分位点方式で、期待比率は60% / 20% / 20%。
新規画像が増えても既存グループの割当は原則として変わらない。
ただし小さい層では実際の比率がずれる近似方式である。
分割規則を変えた場合は `--dataset-version` を上げる。

### ラベル品質区分

- `A`: `verified`、`owner_verified`、`double_checked`、
  `verification_status`、`label_quality: "A"` など、明示的な
  確認済み情報があるラベルだけ。入力者がオーナーかどうかでは
  推測しない
- `B`: 通常の手入力・コミュニティ入力（旧形式で `source` が
  無いものを含む）
- `C`: `source: "ocr-confirmed"` などの予測確定。主評価から外し、
  別集計する
- `X`: `discarded/`、「リザルトでない」申告、壊れたラベル、
  明示的に対象外・海外版・AP画面と記録されたもの。評価しない

主評価は品質A/Bの重複グループ代表。全体・アーカイブ、直近
（既定180日、`--recent-days` と `--reference-date` で変更可）、
分割、時期、アスペクト比、解像度帯、形式、画面種別、取得元、
マスターデータ有無で層別し、曲名・難易度の正解/null/誤判定、
判定数、結果なし、失敗分類タグ、件数照合を出す。

同じ入力・同じ引数では同じ出力になる。生成日時は既定で省略し、
必要な場合だけ `--generated-at` で明示する。

### プライバシー

マニフェストとレポートには Discord のユーザーID・メッセージID・
チャンネルID、プレイヤー名、名前切り抜きを出さない。
バックフィル画像のファイル名に含まれる長いIDも
`relative_path` では `redacted` に置き換える。実ファイルとの照合は
`image_id` / `sha256` で行う。

## 設定

| 環境変数 | 既定値 | 説明 |
|---|---|---|
| LABELING_DATA_DIR | /app/data/labeling | 画像とラベルの保存先 |
| MUSICS_JSON | /app/assets/musics.json | 曲名の入力補完に使う（無ければ補完なし） |
| LABELING_PORT | 53750 | 待ち受けポート |

## 注意

- 認証は無い。公開インターネットに出さず、Tailscale や LAN 内からの
  アクセスに限定すること（result-calc のポート公開と同じ運用）

## ラベル形式（難易度はプレイヤーごと）

曲名は共通、難易度はプレイヤーごとに保存する。切断者・逆引き不能は
`difficulty: null`。レベルは認識・保存せず、表示・送信のときに
曲名×難易度からマスターデータで引く（描画側）。

```json
{
  "song_title": "曲名",
  "players": [
    {"difficulty": "MASTER", "perfect": 0, "great": 0, "good": 0, "bad": 0, "miss": 0}
  ],
  "labeled_at": "...",
  "source": "manual"
}
```

旧形式ラベル（トップレベル `difficulty` / `level`）・旧予測
（`song_level` 入り、マルチで難易度コピー）・旧カード状態も読み替え
できる。1 人はトップ難易度をそのプレイヤーへ、複数人は判定合計が
マスターデータの総ノーツ数と一意に一致した人だけ難易度を埋め、
残りは null。

保存済みデータを新形式へ一括移行するには
`migrate_multi_difficulty.py`（既定 dry-run、`--execute` で書き換え、
書き換え前にバックアップを取る。dashboard の `corrected_json` は
`--dashboard-db` 指定時のみ）を使う。

精度計測の難易度はプレイヤー単位で数える。真値 null は分母から外して
カバー率を併記し、予測 null は不正解として数える。
