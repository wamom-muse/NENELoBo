# Colab 学習ノートブック（PERFECT / MISS ラベル位置検出）

プロセカのリザルト画像から `PERFECT` / `MISS` ラベルの矩形位置を検出する小型モデル（**フォールバック専用**）を Google Colab で学習・ONNX 書き出しするための雛形です。

## 実行手順

1. **データセット書き出し（ローカル / サーバー側）**
   ```sh
   cd labeling-app
   python3 dataset_export.py export \
     --data-dir /app/data/labeling \
     --output-dir ./exported-datasets \
     --dataset-version colab-v1 \
     --dry-run

   python3 dataset_export.py export \
     --data-dir /app/data/labeling \
     --output-dir ./exported-datasets \
     --dataset-version colab-v1
   ```
   - 対象は人間が確認済みの `.boxes.json`（`manual` / `auto-confirmed`）のみ。自動下書き（`.boxes-draft.json`）は除外されます。
   - 個人情報・曲名・プレイヤー名・ユーザーID・メッセージIDは含まれません。
   - 既存出力先の上書きはエラーになるため、更新時は `--dataset-version` を上げて分けてください。

2. **Google Drive 配置**
   - 書き出された `<dataset-version>/` フォルダ（`images/`, `annotations.jsonl`, `manifest.json`, `README.md`）を Google Drive に配置します。
   - 推奨パス例: `MyDrive/nenelobo-datasets/<dataset-version>/`

3. **Colab で開く**
   - [train_perfect_miss.ipynb](./train_perfect_miss.ipynb) を Google Colab で開きます（GitHub 経由または Drive アップロード）。

4. **ランタイム選択**
   - メニューの `ランタイム` → `ランタイムのタイプを変更` → ハードウェアアクセラレータに **T4 GPU**（または利用可能な GPU）を選択します。
   - 合成小データによる読み込み・拡張セルの動作確認だけなら CPU でも実行できます。

5. **実行順**
   - セルを上から順に実行します。
     1. 環境確認・シード固定・設定（`DATASET_DIR` / `OUTPUT_DIR` を配置パスへ合わせる）
     2. Google Drive マウント
     3. （実データ未配置時のみ）合成小データの生成
     4. `manifest.json` / `annotations.jsonl` 読み込み・ハッシュ記録・split リーク検査
     5. 座標変換（原画像基準 ⇔ 5:3 中央切り抜き 1800×1080）の往復確認
     6. 劣化拡張（JPEG 圧縮・縮小拡大ぼかし・色調・グレースケール・ノイズ・切り取りずれ/余白＋矩形追従）の確認
     7. PyTorch `Dataset` / `DataLoader` 構築
     8. モデル構築（`torchvision` SSDLite / MobileNetV3-Large、入力 640px）
     9. `dev` での学習と `validation` での評価（best チェックポイント保存）
     10. ONNX 書き出し・出力整合確認・`model_meta.json`（seed / データ版 / manifest ハッシュ）保存

6. **ONNX の持ち帰り先**
   - Drive の出力先（既定: `MyDrive/nenelobo-models/perfect-miss/<dataset-version>/`）に以下が保存されます。
     - `perfect_miss_ssdlite_mobilenetv3_640.onnx`
     - `model_meta.json`
   - 学習済み重み（`.onnx` / `.pt`）は**リポジトリにコミットせず**、ローカル／本番の `python-result-calc` が参照するモデル配置ボリューム（外部マウントディレクトリ）へ持ち帰ってオフライン評価にかけてください。

## モデル選定とライセンス注意

- **第一候補: `torchvision` SSDLite / MobileNetV3-Large（入力 640px）**
  - `torchvision` は BSD-3-Clause ライセンスであり、ライセンス条件が緩やかで商用・再配布・サーバー組み込み時の制約が少ないため第一候補としています。
  - 入力は 5:3 中央切り抜き後の画像を `640×640` にリサイズして推論します（出力は 5:3 中央切り抜き空間の正規化座標 `[x0, y0, x1, y1]` とクラス確率）。
- **YOLO 系（Ultralytics 等）について**
  - NENELoBo 本体は AGPL-3.0 でありソフトウェアライセンス自体は整合しますが、YOLO 系は事前学習済み重み・エコシステム側の配布条件や利用規約の確認が別途必要になります。比較検証で採用を検討する場合は、学習コード・重みファイル双方の配布条件を事前に確認してください。

## Split 方針と採用ゲート

- **Split 定義（既存 `manifest` の決定的 split を再利用・近重複は同一 split）**
  - `dev` = **train**（モデル学習のみに使用）
  - `validation` = **val**（モデル比較・ハイパーパラメータ調整・閾値調整に使用）
  - `test` = **holdout**（**最終評価専用。学習・閾値調整・モデル選択には一切使わない**）
- **採用ゲート**
  - 本モデルは既存 OCR パイプラインでラベル検出に失敗した場合の **フォールバック専用** です。
  - 採用条件は、オフライン最終評価の **holdout（`test` split）において既存パイプライン比で完全一致率 +3 ポイント以上** の改善を確認できた場合のみとします。
