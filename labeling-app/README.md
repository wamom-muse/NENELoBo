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

完全重複（SHA-256）は常に対象にする。近重複は512bit知覚ハッシュの
距離が既定6以下の場合だけ候補にし、候補グループの既存メンバー全員と
距離6以下（完全連結）で、アスペクト比の相対差が3%以下、ラベル署名・
真値人数・ラベル由来の画面種別が矛盾しない場合だけ同じグループにする。
処理順はSHA順で決定的なリーダークラスタリングであり、A-B、B-Cは近いが
A-Cは遠い、という推移的な鎖状結合は起きない。グループ内のユニークSHA数
にも上限25件の safeguard がある。

既定閾値を6にしたのは、リザルト画面では静的UIが大半を占め、別プレイ
でも知覚ハッシュ距離が小さくなりやすいためである。合成検証では、同一
画像のJPEG再圧縮・リサイズ・軽いぼけ／ノイズは距離0〜1程度に収まった。
それでも近重複判定は近似であり、同一画像の大きな切り抜きや、内容が
ほぼ同じ別プレイを完全には分けられない。近重複を止めて完全一致だけに
する場合は `--near-duplicate-threshold -1` を指定する。

評価ではグループ代表を1件だけ数え、同一グループが `dev` /
`validation` / `test` をまたがない。分割はグループIDと層（時期・
アスペクト比・画面種別・取得元）のハッシュによる決定的な分位点方式で、
期待比率は60% / 20% / 20%。ただしリーダークラスタリングの境界は新規
画像の追加で変わることがあり、小さい層では実際の比率もずれる近似方式
である。グループ化・分割規則を変えた場合は `--dataset-version` を上げる。

レポートのinventoryには、ユニークSHA数、完全重複／近重複／混合
グループ数と画像数、最大グループサイズ、グループサイズ分布、品質別
レコード数・ユニークSHA数・グループ数・代表化で落ちた件数、ラベル署名
競合グループ数を出す。最大グループや代表化で落ちたA/B件数が異常に
大きい場合は、ベースライン精度を読む前にグループ化を疑うこと。

### ラベル品質区分と集計の読み方

- `A`: `verified`、`owner_verified`、`double_checked`、
  `verification_status`、`label_quality: "A"` など、明示的な
  確認済み情報があるラベルだけ。入力者がオーナーかどうかでは
  推測しない
- `B`: 通常の手入力・コミュニティ入力（旧形式で `source` が
  無いものを含む）。人間が入力・修正したケースが中心になる
- `C`: `source: "ocr-confirmed"` などの予測確定。人間が予測を
  そのまま確定したケース
- `X`: `discarded/`、「リザルトでない」申告、壊れたラベル、
  明示的に対象外・海外版・AP画面と記録されたもの。評価しない

レポートでは次を分けて出す。

- **主評価（A/B、手入力・修正）**: 修正が必要だった難ケースへ偏る
- **C（予測確定）**: 保存済み予測との一致がほぼ同義になりやすく、
  アンカリング誤ラベルの危険がある
- **人間確認済み全体（A/B/C）**: 人間確認済みラベル全体。ただし
  ラベリングキュー自体が失敗優先のため、全画像の代表ではない

したがって、A/B、C、A/B/Cのどれも全画像に対する母集団精度ではない。
層別表はA/BとA/B/Cを同じ区分で並べ、難ケース偏重のA/Bと人間確認全体
A/B/Cを比較できるようにする。ただしA/B/C層別も、失敗優先キューで
確認された範囲の集計であり、母集団精度ではない。

JSONでは後方互換のため既存 `slices` を主評価A/Bの層別のまま残し、
`slices_by_cohort.A_B` / `slices_by_cohort.A_B_C` に両コホートの
分割・時期・アスペクト比・解像度帯・形式・画面種別・取得元・
マスターデータ有無別集計を入れる。レポート形式は
`report_format_version` で示し、グループ化・分割規則を変えていない
ため `dataset_version` は上げない。

交差表は `cross_tabs_by_cohort` に入れる。

- A/BとA/B/C: 曲名状態（正解／null／誤／予測なし）×
  難易度状態、曲名状態 × 判定数状態
- A/B/C: 時期 × アスペクト比、時期 × 画面種別、
  アスペクト比 × 画面種別、ラベル品質 × 時期、
  ラベル品質 × 直近区分

曲名・難易度・判定数状態は画像単位で分類する。難易度は真値不明の
プレイヤーを除き、全行正解を「正解」、誤ありを「誤」、誤なしで
nullありを「null」、真値が判明した行が無い場合を「真値不明」とする。
判定数は「エラー行」「人数不一致」「判定数不一致」の順に優先し、
結果行が無い場合は「結果なし」とする。予測なしも含めるため、
状態交差表の合計は対象件数と一致する。定義はJSONの
`cross_tab_definitions` にも入れる。

時期・アスペクト比・画面種別などの交差セルには通常の集計に加え、
全体・行内・列内構成比を入れる。ラベル品質 × 時期／直近区分の
列内構成比を見ると、時期ごとのB/C構成差を確認できる。失敗タグは
`failure_tags_by_cohort` と、時期・画面種別・アスペクト比別の
`failure_tags_by_dimension` にも入れる。Markdownでは層別比較、
交差表、A/B・A/B/C失敗タグ、A/B/Cの次元別主要失敗タグを示す。

同じ入力・同じ引数では同じ出力になる。生成日時は既定で省略し、
必要な場合だけ `--generated-at` で明示する。

### プライバシー

マニフェストとレポートには Discord のユーザーID・メッセージID・
チャンネルID、プレイヤー名、名前切り抜きを出さない。
バックフィル画像のファイル名に含まれる長いIDも
`relative_path` では `redacted` に置き換える。実ファイルとの照合は
`image_id` / `sha256` で行う。

## 認識チューニング Phase 1（トレースとキャッシュ再評価）

運用者専用トレースは、result-calc 側で `OCR_ALLOW_TRACE=1` を明示し、
運用者キーで認証されたリクエストだけに返る。公開APIのユーザーキーや
匿名では `trace=1` を付けても取得できない。常時保存はせず、リプレイ時に
保存先を明示した場合だけJSONLへ書く。

収集は上限と層別サンプルを付け、まず dry-run で内訳を見る。
`--manifest` 指定時は Phase 0 の `evaluation_representative` だけが候補になり、
同一SHAのpairファイルが複数あっても代表pairを1件だけ残す。層別選択では
同一groupの近重複も複数選ばない。backfill 原本など `labeling/images` に
対応するラベル付き pair が無い代表は「対応pairが無い件数」、同一SHAで
除外したpairは「重複pair除外」として表示される（黙って落とさない）。
主層はラベル品質×主要失敗タグで比例配分し、非空層には可能な範囲で
最低1件を割り当てる。副次的に時期・アスペクト比・画面種別・split の
未充足値を優先し、結果なし、曲名null、portrait、multi、2023年以前、
Bラベルなどの重要層を先に1件ずつ確保する。上限が重要層の数より小さい
場合は、その順序が優先順位になる。同じ入力・同じ `--seed`
（既定 `20261223`）では同じ集合になる。

```sh
# 収集時だけ .env に OCR_ALLOW_TRACE=1 を追加し、result-calc を再作成する
# bash ./update.sh python-result-calc

# 20件スモーク: まず dry-run（OCR送信もファイル書き込みもしない）
docker compose -f docker-compose.prod.yml exec labeling-app \
  python evaluate.py --replay --limit 20 --stratified --seed 20261223 \
  --manifest /app/data/labeling/tuning/phase0/manifest.json \
  --trace-output /app/data/labeling/tuning/traces-smoke.jsonl --dry-run

# 20件スモーク収集
docker compose -f docker-compose.prod.yml exec labeling-app \
  python evaluate.py --replay --limit 20 --stratified --seed 20261223 \
  --manifest /app/data/labeling/tuning/phase0/manifest.json \
  --trace-output /app/data/labeling/tuning/traces-smoke.jsonl

# 300件層別収集（dry-run で内訳と再開スキップ件数を確認してから本実行）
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

`--concurrency` は1〜3（既定1）。result-calc側も同時実行数を1〜3で
自動調整し、labeling-appは低優先sourceとして送るため、通常投稿を
追い越さない。トレース収集では最初の成功を確認するまで逐次実行し、
設定ミス時に大量送信しない。

トレースJSONLは1件ごとに追記・flushされる。途中失敗や中断の後は、
同じコマンドを再実行すると収録済み `image_id` をスキップして再開する。
既存ファイルは既定で上書きしない。作り直す場合だけ
`--overwrite-trace` を付け、その場合も最初のトレース取得に成功するまでは
既存ファイルを消さない。壊れた既存JSONLは行番号付きでエラーになる。
進捗は10件ごとに成功・スキップ・失敗・経過時間と、実測からの概算ETAを表示する。

```sh
# 保存済み候補だけから閾値を変えて再評価する（OCR再実行なし）
python trace_evaluate.py /app/data/labeling/tuning/traces-300.jsonl
python trace_evaluate.py /app/data/labeling/tuning/traces-300.jsonl \
  --set jacket_min_margin=3
python trace_evaluate.py /app/data/labeling/tuning/traces-300.jsonl \
  --thresholds-json '{"title_levenshtein_max_distance": 3}' --json

# 最初のチューニング仮説を選ぶための集計（識別子・曲名は出さない）
docker compose -f docker-compose.prod.yml exec labeling-app \
  python trace_analyze.py /app/data/labeling/tuning/traces-300.jsonl \
  --manifest /app/data/labeling/tuning/phase0/manifest.json

# 収集が終わったら .env から OCR_ALLOW_TRACE を外し、result-calc を再作成する
# bash ./update.sh python-result-calc
```

JSONLは1画像1行で、`{"trace": {...}, "label": {...}}` envelope。
トレース単体だけの行も読める。`trace` には画像SHA-256、画面種別、
コード版、マスターデータ版、設定ハッシュ、段階別所要時間、曲情報
ブロック・ジャケット・PERFECT/MISS・プレイヤー行の正規化座標、
ジャケット／曲名／難易度／判定数候補、最終仲裁と最終結果が入る。
プレイヤー名、名前切り抜き、Discord ID、秘密情報は含めない。

再評価で上書きできるのは、ジャケット距離／マージン、曲名候補採用
閾値、難易度逆引き・マルチでの画面ラベル使用、判定数候補の信頼度・
残差補正・先頭候補フォールバックなど、保存済み候補の選別条件だけ。
切り抜き、OCR、前処理、候補生成そのものの変更は保存済みトレースでは
再現できないため、未対応項目を指定するとエラーになる。警告は種類ごとに
件数付きで集約される。候補切り捨ての警告は、閾値を緩める上書きが
影響し得る場合だけ表示され、その再評価が下限評価になることを示す。

コード版・マスターデータ版・設定ハッシュが混在する場合は警告する。
期待値を固定したい場合は `--expected-code-version` /
`--expected-config-hash` を指定する。収集が終わったら
`OCR_ALLOW_TRACE` を外して result-calc を再作成すること。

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

## 座標入力（PERFECT / MISS 矩形）

ヘッダーの「座標入力」でモードを切り替えると、キューが座標未入力優先
（オーナーは予測とラベルの不一致・例外レイアウト先行、鯖民は下書き確認で
済むもの先行）になり、画像上に矩形をドラッグで指定できる。
移動・リサイズ（右下の丸）・削除・クラス変更（矩形をクリックしてから
PERFECT / MISS ボタン）に対応。スマホ幅では判定数フォームを畳む。

保存先はラベル JSON とは別のサイドカー `<画像名>.boxes.json`
（ラベル保存の上書きで座標が消えないため）。座標は原画像基準の
正規化値（0〜1）で、`coordinate_space: "original_image_normalized"` を
明示する。学習前処理（5:3 中央切り抜き→1800×1080）基準への変換は
`boxes.to_center_crop_box` が担う。

```json
{
  "image": "....png",
  "coordinate_space": "original_image_normalized",
  "boxes": [
    {"class": "PERFECT", "x0": 0.1, "y0": 0.2, "x1": 0.3, "y1": 0.25,
     "source": "manual"}
  ],
  "source": "manual",
  "updated_at": "...",
  "updated_by": {"id": "...", "username": "..."}
}
```

自動生成座標の下書きは `<画像名>.boxes-draft.json`（同じ形式。
`coordinate_space: "center_crop_5_3_normalized"` なら表示時に原画像基準へ
変換）か、予測サイドカー内の `label_boxes` /
`perfect_label_boxes` + `miss_label_boxes` から読む。下書きをそのまま
保存すると `source: "auto-confirmed"`、少しでも動かすと `"manual"` になる。
矩形 0 件の保存は「ラベルなし確認」として扱う。
