import os

# Gunicorn configuration module. Values may be overridden via environment variables.

def _int_env(name, default):
    try:
        return int(os.environ.get(name, default))
    except Exception:
        return default

def _str_env(name, default):
    return os.environ.get(name, default)

# Worker/process settings
workers = _int_env('GUNICORN_WORKERS', 2)
threads = _int_env('GUNICORN_THREADS', 4)
worker_class = _str_env('GUNICORN_WORKER_CLASS', 'gthread')

# Timeout settings (seconds)
timeout = _int_env('GUNICORN_TIMEOUT', 120)
graceful_timeout = _int_env('GUNICORN_GRACEFUL_TIMEOUT', 30)

# Logging (inherit from environment or reasonable defaults)
loglevel = _str_env('GUNICORN_LOGLEVEL', 'info')

# Bind address is provided on the gunicorn CLI; this file mainly exposes tuning params.
# Note: 以前は post_fork で warmup 学習スレッドを起動していたが、学習系は
# 2026-12-10 に廃止したため、ワーカー起動時の追加処理は無い。
