"""Cross-platform launcher for DVCmate central FastAPI server (.env aware).

Supports:
  python -m server.run             # run uvicorn directly
  python -m server.run --watchdog  # auto-restart supervisor (self-healing for unattended ops)

Zero-downtime restart (Linux, watchdog mode): send SIGHUP to the watchdog
(`./run_server.csh restart`). The watchdog owns the listening socket, so the new server process
starts accepting on the same port while the old one stops accepting and finishes the answers it
is still streaming (up to GRACEFUL_SHUTDOWN_SEC, default 600s). New visitors are never refused.
"""

from __future__ import annotations

import inspect
import logging
import os
import select
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional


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


def env_file_path(root_dir: Path) -> Path:
    """.env location: ENV_FILE env var if set (relative = from repo root), else <repo root>/.env."""
    raw = os.environ.get("ENV_FILE", "").strip()
    if not raw:
        return root_dir / ".env"
    return (root_dir / os.path.expanduser(raw)).resolve()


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


def _listen_address() -> tuple:
    host = os.environ.get("HOST", "0.0.0.0").strip() or "0.0.0.0"
    port = int(os.environ.get("PORT", "8080"))
    return host, port


def _open_shared_socket() -> Optional[socket.socket]:
    """Listening socket owned by the watchdog and inherited by server processes (Unix only)."""
    if os.name != "posix":
        return None
    host, port = _listen_address()
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(2048)
    sock.set_inheritable(True)
    return sock


def _spawn_server(root_dir: Path, sock: Optional[socket.socket]) -> tuple:
    """Start one server process. Returns (process, ready_read_fd or None)."""
    cmd = [sys.executable, "-m", "server.run"]
    env = dict(os.environ)
    pass_fds: tuple = ()
    ready_r: Optional[int] = None
    if sock is not None:
        ready_r, ready_w = os.pipe()
        cmd += ["--fd", str(sock.fileno())]
        env["SPICEMATE_READY_FD"] = str(ready_w)
        pass_fds = (sock.fileno(), ready_w)
    print(f"[DVCmate Watchdog] Starting server process: {' '.join(cmd)}", flush=True)
    proc = subprocess.Popen(cmd, cwd=str(root_dir), env=env, pass_fds=pass_fds)
    if sock is not None:
        os.close(ready_w)  # parent keeps only the read end
    return proc, ready_r


def _wait_ready(proc: subprocess.Popen, ready_r: Optional[int], timeout: float = 90.0) -> bool:
    """True once the new process finished start-up (it writes to the ready pipe)."""
    if ready_r is None:
        return True
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return False
            r, _, _ = select.select([ready_r], [], [], 0.5)
            if r:
                return bool(os.read(ready_r, 1))
        return False
    finally:
        os.close(ready_r)


def _run_watchdog(root_dir: Path) -> None:
    """Supervise `python -m server.run`, restart it on crash, and hot-swap it on SIGHUP."""
    stopping = False
    restart_requested = False
    child: Optional[subprocess.Popen] = None
    draining: List[subprocess.Popen] = []  # old processes finishing their in-flight answers

    def _handle_stop(signum, _frame):
        nonlocal stopping
        stopping = True
        print(f"[DVCmate Watchdog] Received signal {signum}, stopping server...", flush=True)
        for p in [child, *draining]:
            if p is not None and p.poll() is None:
                try:
                    p.terminate()
                except OSError:
                    pass

    def _handle_restart(_signum, _frame):
        nonlocal restart_requested
        restart_requested = True

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, _handle_restart)

    try:
        sock = _open_shared_socket()
    except OSError as exc:
        print(f"[DVCmate Watchdog] Could not open the listening socket ({exc}); restart will not be seamless.", flush=True)
        sock = None

    backoff_steps = (3, 10, 30, 60)
    rapid_crash_count = 0

    while not stopping:
        started_at = time.monotonic()
        child, ready_r = _spawn_server(root_dir, sock)
        if ready_r is not None:
            _wait_ready(child, ready_r)

        while True:
            draining = [p for p in draining if p.poll() is None]
            rc = child.poll()
            if rc is not None:
                break
            if stopping:
                break
            if restart_requested:
                restart_requested = False
                if sock is None:
                    print("[DVCmate Watchdog] Seamless restart needs Linux; restarting the plain way.", flush=True)
                    child.terminate()
                    continue
                print("[DVCmate Watchdog] Restart requested: starting a new server process...", flush=True)
                new_child, new_ready = _spawn_server(root_dir, sock)
                if _wait_ready(new_child, new_ready):
                    old = child
                    child = new_child
                    started_at = time.monotonic()
                    old.terminate()  # stops accepting; finishes in-flight answers, then exits
                    draining.append(old)
                    print(
                        f"[DVCmate Watchdog] New server (PID {child.pid}) is serving. "
                        f"Old server (PID {old.pid}) finishes running answers and exits.",
                        flush=True,
                    )
                else:
                    print("[DVCmate Watchdog] New server failed to start; keeping the current one.", flush=True)
                    if new_child.poll() is None:
                        new_child.kill()
                    new_child.wait()
                continue
            time.sleep(0.5)

        if stopping:
            for p in [child, *draining]:
                try:
                    p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    print(f"[DVCmate Watchdog] Server PID {p.pid} did not exit in 10s, killing...", flush=True)
                    p.kill()
                    p.wait()
            break

        uptime = time.monotonic() - started_at
        if uptime >= 60.0:
            rapid_crash_count = 0
        else:
            rapid_crash_count += 1
        delay = backoff_steps[min(rapid_crash_count, len(backoff_steps) - 1)]
        print(
            f"[DVCmate Watchdog] Server exited unexpectedly (rc={rc}, uptime={uptime:.1f}s). "
            f"Restarting in {delay}s...",
            flush=True,
        )
        slept = 0.0
        while not stopping and slept < delay:
            time.sleep(0.5)
            slept += 0.5

    if sock is not None:
        sock.close()
    print("[DVCmate Watchdog] Stopped cleanly.", flush=True)


def signal_ready() -> None:
    """Called once the app finished start-up; tells the watchdog it may retire the old process."""
    fd = os.environ.pop("SPICEMATE_READY_FD", "")
    if not fd:
        return
    try:
        os.write(int(fd), b"1")
        os.close(int(fd))
    except (OSError, ValueError):
        pass


def main() -> None:
    if sys.version_info < (3, 9):
        raise SystemExit(f"Python 3.9+ required, got {sys.version}")

    root_dir = Path(__file__).resolve().parent.parent
    load_dotenv_file(env_file_path(root_dir))

    if "--watchdog" in sys.argv[1:]:
        _run_watchdog(root_dir)
        return

    host, port = _listen_address()
    import uvicorn

    # Suppress repetitive /api/presence & /api/health 200 OK lines from access log
    logging.getLogger("uvicorn.access").addFilter(_QuietPollingAccessFilter())

    kwargs = {}
    # On restart the old process may finish answers that are still streaming, but not forever
    if "timeout_graceful_shutdown" in inspect.signature(uvicorn.Config).parameters:
        kwargs["timeout_graceful_shutdown"] = int(os.environ.get("GRACEFUL_SHUTDOWN_SEC", "600"))
    args = sys.argv[1:]
    if "--fd" in args:
        fd = int(args[args.index("--fd") + 1])
        print(f"[DVCmate] Starting central server (PID {os.getpid()}) on shared socket :{port}", flush=True)
        uvicorn.run("server.main:app", fd=fd, **kwargs)
        return
    print(f"[DVCmate] Starting central server on http://127.0.0.1:{port} (bind {host}:{port})", flush=True)
    uvicorn.run("server.main:app", host=host, port=port, **kwargs)


if __name__ == "__main__":
    main()
