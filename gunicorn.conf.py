import os
import subprocess
import sys
from pathlib import Path

bind = os.environ.get("GUNICORN_BIND", "0.0.0.0:8000")

# 2 * cores + 1 is standard recommendation for I/O bound web workloads
# Keep workers=2, threads=4 by default so Render free tier (512MB) avoids swap/OOM while handling 10+ VUs
workers = int(os.environ.get("GUNICORN_WORKERS", 2))
threads = int(os.environ.get("GUNICORN_THREADS", 4))
worker_class = os.environ.get("GUNICORN_WORKER_CLASS", "gthread")

timeout = int(os.environ.get("GUNICORN_TIMEOUT", 120))
keepalive = int(os.environ.get("GUNICORN_KEEPALIVE", 5))

# Logging to stdout / stderr for container visibility
accesslog = "-"
errorlog = "-"
loglevel = os.environ.get("GUNICORN_LOG_LEVEL", "info")
access_log_format = '%(h)s %(l)s %(u)s %(t)s "%(r)s" %(s)s %(b)s "%(f)s" "%(a)s" %(D)sµs'

# Security & Process management
proc_name = "procuresphere_gunicorn"
daemon = False
preload_app = os.environ.get("GUNICORN_PRELOAD", "true").lower() == "true"
max_requests = 1000
max_requests_jitter = 50

_scheduler_proc = None


def when_ready(server):
    """Ensure the periodic scan loop runs even if Gunicorn is started without entrypoint.sh."""
    global _scheduler_proc
    flag = os.environ.get("ENABLE_WEB_SCHEDULER", "true").strip().lower()
    if flag not in ("1", "true", "yes") or os.environ.get("_WEB_SCHEDULER_STARTED") == "1":
        return
    manage_py = Path(__file__).resolve().parent / "manage.py"
    if not manage_py.is_file():
        return
    interval = str(max(5, int(os.environ.get("WEB_SCHEDULER_INTERVAL", "30") or 30)))
    server.log.info("Starting fallback web scheduler loop (interval=%ss)...", interval)
    _scheduler_proc = subprocess.Popen(
        [sys.executable, str(manage_py), "run_scheduled_scans", "--loop", "--interval", interval]
    )


def on_exit(server):
    """Cleanly stop the fallback web scheduler process on Gunicorn shutdown."""
    global _scheduler_proc
    if _scheduler_proc is not None and _scheduler_proc.poll() is None:
        _scheduler_proc.terminate()
        try:
            _scheduler_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _scheduler_proc.kill()
