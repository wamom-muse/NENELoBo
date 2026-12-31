# Python 3.15は使えない: easyocr依存のscikit-image 0.26.0にcp315ホイールが無く
# （cp314まで）、sdistビルドに落ちてCIが失敗する（2026-12-17確認）。
# scikit-imageがcp315対応したら3.15へ上げる。他サービスは3.15のまま。
FROM python:3.14-slim

# 1. OSパッケージのインストール (tesseract-ocrと依存ライブラリ)
# tesseract-ocr 本体と、実行に必要な依存ライブラリをインストールします。
# slim イメージで apt-get を実行する際は、常に update/cleanup をセットで行い、
# --no-install-recommends を使用して不要なパッケージを削減します。
# libtesseract5 / libleptonica（実行用）は tesseract-ocr の依存で入る。
# 以前入れていた libleptonica-dev はヘッダ・静的ライブラリを含む開発用で、
# 実行には不要なため外した（イメージ軽量化）。
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        tesseract-ocr \
        # カード描画で M PLUS 1 に無い記号（♣・★・♪等）の
        # フォールバック用 DejaVu Sans / Bold（約2.3MB）。
        # card_render.py が欠落グリフだけこのフォントで描く。
        fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

# リザルト画像カード（/render-card）の日本語描画用フォント M PLUS 1。
# fonts-noto-cjk は apt パッケージが数百MBでイメージが肥大化するため、
# 約4MBの可変フォント1ファイル（wght 100-900、Medium/Bold を
# card_render.py が variation で指定）を google/fonts から取得する。
# コミット固定＋SHA256検証（ADD --checksum、BuildKit必須）で、
# 取得内容が変わったらビルドが失敗するようにしてある。
# ライセンスは SIL Open Font License 1.1 で、OFL.txt も同梱する。
ADD --checksum=sha256:32dab296a06c3e87841ecd2bc9912434a964ad541e22ea19f764969dae93fced \
    https://raw.githubusercontent.com/google/fonts/badb95c58fccad31fa1c5c29c5dcbced87d695ec/ofl/mplus1/MPLUS1%5Bwght%5D.ttf \
    /usr/share/fonts/truetype/mplus1/MPLUS1-wght.ttf
ADD --checksum=sha256:04971e3fcee60b247395150d93b3616f6a0b092572332c96187b472976553abc \
    https://raw.githubusercontent.com/google/fonts/badb95c58fccad31fa1c5c29c5dcbced87d695ec/ofl/mplus1/OFL.txt \
    /usr/share/fonts/truetype/mplus1/OFL.txt
# リモートADDのファイルは権限600になるため、読み取り可能にしておく
RUN chmod 644 /usr/share/fonts/truetype/mplus1/MPLUS1-wght.ttf \
              /usr/share/fonts/truetype/mplus1/OFL.txt

WORKDIR /usr/src/app
COPY requirements.txt .

# 2. Python依存関係のインストール
# pip install はキャッシュを使用しない設定(--no-cache-dir)で行い、
# numpy/torchのバージョンを固定してインストールします。
# numpyとtorchは通常、ビルド済みホイールが提供されているため、build-essentialは多くの場合不要です。
# torch/torchvision は CPU 専用ホイールを使う（実行は CPU のみのため、
# PyPI の通常版に含まれる CUDA 一式・数GBを入れない）。
# --extra-index-url にするのが大事: --index-url だけだと依存パッケージまで
# pytorch の index から探しに行き、typing-extensions のホイール不整合から
# sdist ビルドに落ちて flit_core が見つからず失敗する（2026-12-10 の CI 失敗）。
# +cpu 版は pytorch の index にしか無いので、通常依存は PyPI から引かれる。
RUN pip install --no-cache-dir numpy==2.5.5 && \
    pip install --no-cache-dir \
        torch==2.15.0+cpu torchvision==0.29.2+cpu \
        --extra-index-url https://download.pytorch.org/whl/cpu && \
    pip install --no-cache-dir -r requirements.txt && \
    # 実行に不要な同梱物（C++ヘッダ・テスト・静的ライブラリ）を同じ
    # レイヤー内で落とす。後段レイヤーで消してもイメージは小さくならない。
    SITE_PACKAGES="$(python3 -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')" && \
    rm -rf "$SITE_PACKAGES/torch/include" \
           "$SITE_PACKAGES/torch/test" \
           "$SITE_PACKAGES/torchvision/include" && \
    find "$SITE_PACKAGES" -name '*.a' -delete

# 3. アプリケーションコードのコピー
# 列挙ではなくディレクトリ全体をコピーする（custom_chart_marker.py 等の
# 新規モジュールも自動で入る）。列挙式に変える場合は全モジュールを列挙すること。
COPY . .

# 環境変数とCMDは元の設定を維持
ENV GUNICORN_WORKERS=2
# ... (その他ENV)
CMD ["gunicorn", "-b", "0.0.0.0:53744", "--config", "./gunicorn_conf.py", "result_calc:app"]