FROM python:3.15-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py entries.py store.py sekai_rec.py discord_api.py api_keys.py best_ledger.py ./

EXPOSE 53751
# SQLite の状態DBを扱うためワーカーは1つに固定する
CMD ["gunicorn", "--bind", "0.0.0.0:53751", "--workers", "1", "--threads", "4", "app:app"]
