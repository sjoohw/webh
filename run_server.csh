#!/bin/csh -f
# SPICEmate Central FastAPI Server Launcher for Linux csh/tcsh
# Usage:
#   ./run_server.csh          # foreground run with auto-restart watchdog (Ctrl+C to stop)
#   ./run_server.csh bg       # background run with auto-restart watchdog (logs to server.log, PID in server.pid)
#   ./run_server.csh direct   # foreground run without watchdog (for debugging)
#   ./run_server.csh stop     # stop background server/watchdog
#   ./run_server.csh restart  # seamless restart of the background server (new visitors are never refused;
#                             # answers already streaming finish on the old process, up to GRACEFUL_SHUTDOWN_SEC)
# Optional override:
#   setenv PYTHON_BIN /path/to/python3 ; ./run_server.csh

set SCRIPT_DIR = `dirname "$0"`
set ROOT_DIR = `(cd "$SCRIPT_DIR" && pwd)`
cd "$ROOT_DIR"

# Use the external kill binary, never the csh/tcsh builtin: the builtin treats "No such process"
# (a stale server.pid after a crash) as a shell error and silently ends the whole script, even
# with >& /dev/null, so the server never starts. The external binary just returns a non-zero status.
set KILL = "/bin/kill"
if ( ! -x "$KILL" && -x /usr/bin/kill ) set KILL = "/usr/bin/kill"

set MODE = "fg"
if ( $#argv > 0 ) then
    set MODE = "$argv[1]"
endif

if ( "$MODE" == "stop" ) then
    if ( -f "$ROOT_DIR/server.pid" ) then
        set PID = `cat "$ROOT_DIR/server.pid"`
        if ( "$PID" != "" ) then
            "$KILL" "$PID" >& /dev/null
            if ( $status == 0 ) then
                echo "[SPICEmate] Stopping server/watchdog (PID $PID)..."
                set W = 0
                while ( $W < 10 )
                    "$KILL" -0 "$PID" >& /dev/null
                    if ( $status != 0 ) break
                    sleep 1
                    @ W = $W + 1
                end
                echo "[SPICEmate] Stopped server (PID $PID)"
            else
                echo "[SPICEmate] Process $PID not running (cleaning stale server.pid)"
            endif
        endif
        rm -f "$ROOT_DIR/server.pid"
    else
        echo "[SPICEmate] server.pid not found."
    endif
    exit 0
endif

if ( "$MODE" == "restart" ) then
    if ( -f "$ROOT_DIR/server.pid" ) then
        set PID = `cat "$ROOT_DIR/server.pid"`
        if ( "$PID" != "" ) then
            "$KILL" -0 "$PID" >& /dev/null
            if ( $status == 0 ) then
                "$KILL" -HUP "$PID"
                echo "[SPICEmate] Restart requested (watchdog PID $PID)."
                echo "[SPICEmate] A new server takes over within ~10s; answers already running finish on the old one."
                echo "[SPICEmate] Progress: tail -f $ROOT_DIR/server.log"
                exit 0
            endif
        endif
    endif
    echo "[SPICEmate] No background server running; starting one."
    rm -f "$ROOT_DIR/server.pid"
    set MODE = "bg"
endif

# Avoid csh/tcsh built-in HOST env var overriding HOST=0.0.0.0 from .env
unsetenv HOST

set PY_CMD = ""
if ( $?PYTHON_BIN ) then
    if ( "$PYTHON_BIN" != "" ) set PY_CMD = "$PYTHON_BIN"
endif

if ( "$PY_CMD" == "" && -x "$ROOT_DIR/.venv/bin/pypy3" ) then
    set PY_CMD = "$ROOT_DIR/.venv/bin/pypy3"
endif
if ( "$PY_CMD" == "" && -x "$ROOT_DIR/.venv/bin/pypy" ) then
    set PY_CMD = "$ROOT_DIR/.venv/bin/pypy"
endif
if ( "$PY_CMD" == "" && -x "$ROOT_DIR/.venv/bin/python3" ) then
    set PY_CMD = "$ROOT_DIR/.venv/bin/python3"
endif
if ( "$PY_CMD" == "" && -x "$ROOT_DIR/.venv/bin/python" ) then
    set PY_CMD = "$ROOT_DIR/.venv/bin/python"
endif

if ( "$PY_CMD" == "" ) then
    which pypy3 >& /dev/null
    if ( $status == 0 ) set PY_CMD = "pypy3"
endif
if ( "$PY_CMD" == "" ) then
    which pypy >& /dev/null
    if ( $status == 0 ) set PY_CMD = "pypy"
endif
if ( "$PY_CMD" == "" ) then
    which python3 >& /dev/null
    if ( $status == 0 ) set PY_CMD = "python3"
endif
if ( "$PY_CMD" == "" ) then
    which python >& /dev/null
    if ( $status == 0 ) set PY_CMD = "python"
endif

if ( "$PY_CMD" == "" ) then
    echo "[ERROR] Python 3.9+ / PyPy3 not found. Create .venv or setenv PYTHON_BIN /path/to/python3"
    exit 1
endif

echo "[SPICEmate] Using Python: $PY_CMD"

# Single-instance guard: refuse duplicate server launch on the same SQLite DB
if ( -f "$ROOT_DIR/server.pid" ) then
    set OLD_PID = `cat "$ROOT_DIR/server.pid"`
    if ( "$OLD_PID" != "" ) then
        "$KILL" -0 "$OLD_PID" >& /dev/null
        if ( $status == 0 ) then
            echo "[SPICEmate] Already running (PID $OLD_PID). Run './run_server.csh stop' first."
            exit 0
        endif
    endif
    rm -f "$ROOT_DIR/server.pid"
endif

if ( "$MODE" == "bg" ) then
    nohup "$PY_CMD" -m server.run --watchdog >& "$ROOT_DIR/server.log" &
    set BG_PID = $!
    echo "$BG_PID" > "$ROOT_DIR/server.pid"
    echo "[SPICEmate] Started in background with auto-restart watchdog (PID $BG_PID, log: $ROOT_DIR/server.log)"
    exit 0
endif

if ( "$MODE" == "direct" ) then
    "$PY_CMD" -m server.run
else
    "$PY_CMD" -m server.run --watchdog
endif
set RC = $status
if ( $RC != 0 ) then
    echo "[ERROR] Server exited with code $RC. Install deps: $PY_CMD -m pip install -r requirements.txt"
    exit $RC
endif
