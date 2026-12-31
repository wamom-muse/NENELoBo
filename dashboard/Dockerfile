FROM python:3.15-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py auth.py config.py entry_service.py internal_api.py ledger_service.py templates.py views.py entries.py store.py sekai_rec.py discord_api.py api_keys.py best_ledger.py ./

EXPOSE 53751
# SQLite の状態DBを扱うためワーカーは1つに固定する
CMD ["gunicorn", "--bind", "0.0.0.0:53751", "--workers", "1", "--threads", "8", "app:app"]
