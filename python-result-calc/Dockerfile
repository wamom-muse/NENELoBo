FROM python:3.9-slim

# 1. OSパッケージのインストール (tesseract-ocrと依存ライブラリ)
# tesseract-ocr 本体と、実行に必要な依存ライブラリをインストールします。
# slim イメージで apt-get を実行する際は、常に update/cleanup をセットで行い、
# --no-install-recommends を使用して不要なパッケージを削減します。
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        tesseract-ocr \
        libtesseract5 \
        # リザルト画像カード（/render-card）の日本語描画用。
        # fonts-noto-cjk は数百MBあるので、数MBの IPAexゴシックで代用する
        fonts-ipaexfont-gothic \
        # tesseractが依存する可能性のある主要なライブラリ (状況に応じて調整)
        libleptonica-dev \
        # numpy/torchがビルドを必要とする場合（通常は不要だが、エラーが出る場合のみ追加）
        # build-essential \
    && rm -rf /var/lib/apt/lists/*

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
RUN pip install --no-cache-dir numpy==1.26.4 && \
    pip install --no-cache-dir \
        torch==2.1.2+cpu torchvision==0.16.2+cpu \
        --extra-index-url https://download.pytorch.org/whl/cpu && \
    pip install --no-cache-dir -r requirements.txt

# 3. アプリケーションコードのコピー
COPY . .

# 環境変数とCMDは元の設定を維持
ENV GUNICORN_WORKERS=2
# ... (その他ENV)
CMD ["gunicorn", "-b", "0.0.0.0:53744", "--config", "./gunicorn_conf.py", "result_calc:app"]