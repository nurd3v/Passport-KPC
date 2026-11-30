"""Gracefully serve the app for the stdlib-only end-to-end test client."""
import signal
import sys
from pathlib import Path

import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import engine
from app.main import app

server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning"))


def request_shutdown(*_):
    server.should_exit = True


signal.signal(signal.SIGTERM, request_shutdown)
if hasattr(signal, "SIGBREAK"):
    signal.signal(signal.SIGBREAK, request_shutdown)
try:
    server.run()
finally:
    engine.dispose()
