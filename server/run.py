"""Cross-platform launcher for SPICEmate central FastAPI server (.env aware).

Supports:
  python -m server.run             # run uvicorn directly
  python -m server.run --watchdog  # auto-restart supervisor (self-healing for unattended ops)
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional


def load_dotenv_file(env_path: Path) -> None:
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            os.environ.setdefault(key, val)


class _QuietPollingAccessFilter(logging.Filter):
    """Drop repetitive 200 OK heartbeat/health lines so server.log stays small for months."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        if ('"POST /api/presence ' in msg or '"GET /api/health ' in msg) and " 200" in msg:
            return False
        return True


def _run_watchdog(root_dir: Path) -> None:
    """Supervise `python -m server.run` and automatically restart on unexpected crash."""
    stopping = False
    child: Optional[subprocess.Popen] = None

    def _handle_stop(signum, _frame):
        nonlocal stopping
        stopping = True
        print(f"[SPICEmate Watchdog] Received signal {signum}, stopping server...", flush=True)
        if child is not None and child.poll() is None:
            try:
                child.terminate()
            except OSError:
                pass

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    backoff_steps = (3, 10, 30, 60)
    rapid_crash_count = 0

    while not stopping:
        started_at = time.monotonic()
        cmd = [sys.executable, "-m", "server.run"]
        print(f"[SPICEmate Watchdog] Starting server process: {' '.join(cmd)}", flush=True)
        child = subprocess.Popen(cmd, cwd=str(root_dir))

        while True:
            rc = child.poll()
            if rc is not None:
                break
            if stopping:
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    print("[SPICEmate Watchdog] Server did not exit in 10s, killing...", flush=True)
                    child.kill()
                    child.wait()
                break
            time.sleep(0.5)

        if stopping:
            break

        uptime = time.monotonic() - started_at
        if uptime >= 60.0:
            rapid_crash_count = 0
        else:
            rapid_crash_count += 1
        delay = backoff_steps[min(rapid_crash_count, len(backoff_steps) - 1)]
        print(
            f"[SPICEmate Watchdog] Server exited unexpectedly (rc={rc}, uptime={uptime:.1f}s). "
            f"Restarting in {delay}s...",
            flush=True,
        )
        slept = 0.0
        while not stopping and slept < delay:
            time.sleep(0.5)
            slept += 0.5

    print("[SPICEmate Watchdog] Stopped cleanly.", flush=True)


def main() -> None:
    if sys.version_info < (3, 9):
        raise SystemExit(f"Python 3.9+ required, got {sys.version}")

    root_dir = Path(__file__).resolve().parent.parent
    load_dotenv_file(root_dir / ".env")

    if "--watchdog" in sys.argv[1:]:
        _run_watchdog(root_dir)
        return

    host = os.environ.get("HOST", "0.0.0.0").strip() or "0.0.0.0"
    port = int(os.environ.get("PORT", "8080"))

    print(f"[SPICEmate] Starting central server on http://127.0.0.1:{port} (bind {host}:{port})", flush=True)
    import uvicorn

    # Suppress repetitive /api/presence & /api/health 200 OK lines from access log
    logging.getLogger("uvicorn.access").addFilter(_QuietPollingAccessFilter())

    uvicorn.run("server.main:app", host=host, port=port)


if __name__ == "__main__":
    main()
