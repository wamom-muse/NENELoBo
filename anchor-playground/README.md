# anchor-playground（直撮りアンカー検出 Web アプリ）

PERFECT / MISS 中心点ヒートマップ検出モデル（`colab/train_perfect_miss.ipynb` で学習）を、
エポック別に切り替えてブラウザから試せる公開試作。HTML 配信・画像受け取り・推論を
この別コンテナが担う。

- 公開経路: dashboard 配下 `https://nenelobo.wamom.f5.si/playground/`（認証なし、検索避け）
- コンテナポート: 53753（compose では `127.0.0.1` バインド。直接公開しない）
- 推論: ONNX Runtime（CPU）。入力 640×640 レターボックス、出力 2ch 160×160 ヒートマップ
- 前処理・ピーク抽出は学習ノートブックの実装を `inference.py` に移植（座標規約を一致させること）

## できること

- リザルト画像のアップロード（ドラッグ＆ドロップ可）／カメラ撮影・自動検出
- エポック別モデルの選択と 2 モデル比較、信頼度しきい値、ヒートマップ重ね表示
- 画角シミュレーター（yaw / pitch / roll / 距離の透視変換をブラウザ側で適用してから推論）
- 失敗事例の任意提出（同意した場合のみ画像＋検出結果を保存）

判定数 OCR までは読まない。中心点が掴めるかの確認用。

## モデル配置

モデルはイメージに含めず、ホストのディレクトリを読み取り専用マウントする
（既定 `/mnt/hdd1/services/nenelobo-anchor-models` → `/app/models:ro`）。

Google Drive の `nenelobo-models/perfect-miss/<dataset_version>/` から取得して、
次のどちらかの形で置く。

### best 単体だけ置く場合

```
nenelobo-anchor-models/
  perfect_miss_center_heatmap_mobilenetv3_640.onnx
  model_meta.json        # 任意。best_epoch と val_metrics を表示に使う
```

### エポック別に置く場合（epoch保存PRの出力一式）

```
nenelobo-anchor-models/
  epochs/
    onnx/
      epoch-01.onnx
      epoch-03.onnx
      ...
      manifest.json      # epoch・ファイル名・sha256・val指標
  perfect_miss_center_heatmap_mobilenetv3_640.onnx   # best も併置可
  model_meta.json
```

`manifest.json` が無くても `epoch-XX.onnx` の走査で拾う。
ファイルの追加・差し替えは mtime / サイズの変化で検知するので、
新しいエポックを置くだけで再起動なしに一覧へ反映される。
モデル未配置でもアプリは起動し、その旨を表示する（`/healthz` は degraded）。

## 環境変数

| 変数 | 既定 | 意味 |
|---|---|---|
| `MODEL_DIR` | `/app/models` | モデル配置ディレクトリ |
| `SUBMIT_DIR` | `/app/submissions` | 失敗事例の保存先 |
| `MAX_UPLOAD_BYTES` | 12582912（12MB） | アップロード上限 |
| `MAX_PIXELS` | 40000000 | 画素数上限（デコード爆弾対策） |
| `MAX_CONCURRENT_INFER` | 2 | 同時推論数（超過分は待ち、タイムアウトで 503） |
| `INFER_QUEUE_TIMEOUT_SECONDS` | 20 | 推論待ちの上限秒 |
| `INFER_RATE_LIMIT` / `INFER_RATE_WINDOW_SECONDS` | 60 / 60 | IP 単位の推論レート制限 |
| `SUBMIT_RATE_LIMIT` / `SUBMIT_RATE_WINDOW_SECONDS` | 5 / 600 | IP 単位の提出レート制限 |
| `SUBMIT_MAX_TOTAL_BYTES` | 536870912（512MB） | 提出保存の総容量上限 |
| `ORT_INTRA_OP_THREADS` | 2 | ONNX Runtime のスレッド数 |
| `TRUST_CLIENT_IP_HEADER` | 無効 | dashboard 中継の `X-Playground-Client-IP` を信じるか |

`TRUST_CLIENT_IP_HEADER` は、このコンテナへ到達できるのが dashboard と
localhost だけという構成（127.0.0.1 バインド＋botnet 内）でのみ有効化すること。
直接公開する構成で有効化するとレート制限を偽装で回避できる。

## セキュリティ・プライバシー前提

- `/api/infer` の画像はメモリ上でのみ処理し、保存しない。ログにも画像データは出さない。
- 画像が保存されるのは `/api/submit` で同意チェックを入れた場合のみ。
  保存先は日付ディレクトリ配下のランダム ID ファイル＋メタデータ JSON。
  公開読み出しエンドポイントは無い。総容量上限とレート制限付き。
- アップロードは JPEG / PNG / WebP のみ（HEIC 非対応）。実デコード検証と画素数上限あり。
- このコンテナには `.env`（Discord トークン等のシークレット）を渡さない。
- dashboard 中継は `/playground/` 配下の GET / POST のみ転送し、
  Cookie / Authorization は転送しない。

## 推論ベンチマーク（bench_onnx.py）

実モデルを python-result-calc へ組み込むか判断するための計測用。
スレッド数（intra-op、0 = ONNX Runtime 既定）× 同時実行数ごとに、
推論単体と前処理＋ピーク抽出込み（end-to-end）のレイテンシ
（p50 / p95）とスループット、セッション生成時間、RSS 増分を測る。
前処理・ピーク抽出は本体と同じ `inference.py` を使う。

playground コンテナのイメージには同梱済みなので、使い捨て実行できる。

```bash
docker run --rm \
  -v /mnt/hdd1/services/nenelobo-anchor-models:/app/models:ro \
  ghcr.io/wamom-question/nenelobo/anchor-playground:latest \
  python bench_onnx.py \
    --model /app/models/perfect_miss_center_heatmap_mobilenetv3_640.onnx \
    --threads 1,2,4,0 --concurrency 1,2 --iterations 50
```

単体実行（onnxruntime / numpy / Pillow が入った環境）でも同じ。

```bash
python bench_onnx.py --model epoch-30.onnx --output-json bench.json
python bench_onnx.py --model epoch-30.onnx --image result.png  # 実画像で前処理込み
```

`--image` 省略時は決定的な合成入力で測る（推論時間は入力内容にほぼ
依存しない）。end-to-end はレターボックス＋テンソル化＋推論＋
ピーク抽出＋逆変換の合計で、画像デコードは含まない。

結果の読み方:

- python-result-calc は同時 2 件で CPU がほぼ飽和しているため、
  組み込む場合はスレッド数を既定のままにせず、`--threads 1` / `2` の
  p50・p95 と同時実行 2 での劣化率を見て決めること。
- 現行パイプラインは中央値約 2.1 秒・p90 約 6 秒。フォールバック
  専用なら常時加算にはならないが、全件に足す場合はこの表の
  end-to-end p50 がそのまま上乗せになる。
- RSS 増分は同一プロセスで設定を切り替える都合上、最初の設定の
  値が最も実態に近い（2 つ目以降はアロケータ再利用で小さく出る）。

## 既知の制限

- 実モデルでの推論速度・精度は未検証（モデル配置後に bench_onnx.py で実測すること）。
- カメラは HTTPS 接続とブラウザの許可が必要。実スマホでの動作は未検証。
- 提出画像の自動削除は未実装。容量上限に達したら手動で掃除すること。
