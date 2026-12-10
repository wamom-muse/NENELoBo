# labeling-app

result-calc の評価・学習用の教師データを、人力で入力するための Web アプリ。

## 仕組み

1. Discord にリザルト画像が投稿されると、`bot` が OCR 処理のついでに画像を
   共有ボリュームの `data/labeling/images/` に保存する（`bot/bot.js` の
   `fetchOCRResult` 内。保存に失敗しても OCR 処理は継続する）
2. このアプリ（http://<サーバー>:53750/）を開くと、未入力の画像が一覧で出る
3. 画像を見ながら正解ラベル（曲名・難易度・レベル・プレイヤーごとの
   PERFECT/GREAT/GOOD/BAD/MISS）を入力して保存する
4. ラベルは画像と同じフォルダに `<画像名>.json` として保存される

## データのエクスポート

```
GET /api/export
```

入力済みラベルを JSON で一括取得できる。評価セットとして result-calc の
正解率計測に使ったり、warmup 用の教師画像に変換したりする想定。

## 設定

| 環境変数 | 既定値 | 説明 |
|---|---|---|
| LABELING_DATA_DIR | /app/data/labeling | 画像とラベルの保存先 |
| MUSICS_JSON | /app/assets/musics.json | 曲名の入力補完に使う（無ければ補完なし） |
| LABELING_PORT | 53750 | 待ち受けポート |

## 注意

- 認証は無い。公開インターネットに出さず、Tailscale や LAN 内からの
  アクセスに限定すること（result-calc のポート公開と同じ運用）
