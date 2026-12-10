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

## Discord メッセージへの反映

bot は1人リザルトの返信を送ると、そのメッセージ情報（チャンネルID・
メッセージID）を `<画像名>.ocr.json` の `discord` フィールドに記録する。
labeling-app でラベルを保存すると、そのメッセージ本文がラベルの内容で
編集され、Discord 上の認識結果も修正済みの表示になる。ラベルを消すと
元の予測表示に戻る。

- 対象は1人リザルト形式のみ（複数人・メドレーの統合メッセージは対象外）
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

## 設定

| 環境変数 | 既定値 | 説明 |
|---|---|---|
| LABELING_DATA_DIR | /app/data/labeling | 画像とラベルの保存先 |
| MUSICS_JSON | /app/assets/musics.json | 曲名の入力補完に使う（無ければ補完なし） |
| LABELING_PORT | 53750 | 待ち受けポート |

## 注意

- 認証は無い。公開インターネットに出さず、Tailscale や LAN 内からの
  アクセスに限定すること（result-calc のポート公開と同じ運用）
