# onnxruntime の wheel が無いため dashboard の python:3.15 ではなく
# 3.13 を使う（2027-01-02 時点で cp313 wheel あり、cp315 なし）。
FROM python:3.13-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py inference.py bench_onnx.py ./
COPY static ./static

RUN mkdir -p /app/models /app/submissions
# 他サービスと同様 rootless Docker 前提（コンテナ内 root = ホストの
# wamom ユーザー）で動かし、提出先ボリュームへ書けるようにする。
# このコンテナには .env（シークレット）を渡さないこと。

EXPOSE 53753
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:53753/healthz', timeout=3)"
# レート制限・セッションキャッシュをプロセス内で持つためワーカーは1つ
CMD ["gunicorn", "--bind", "0.0.0.0:53753", "--workers", "1", "--threads", "8", "--timeout", "60", "app:app"]
