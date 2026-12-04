"""Cross-platform launcher for SPICEmate central FastAPI server (.env aware)."""

from __future__ import annotations

import os
import sys
from pathlib import Path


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


def main() -> None:
    if sys.version_info < (3, 9):
        raise SystemExit(f"Python 3.9+ required, got {sys.version}")

    root_dir = Path(__file__).resolve().parent.parent
    load_dotenv_file(root_dir / ".env")

    host = os.environ.get("HOST", "0.0.0.0").strip() or "0.0.0.0"
    port = int(os.environ.get("PORT", "8080"))

    print(f"[SPICEmate] Starting central server on http://127.0.0.1:{port} (bind {host}:{port})", flush=True)
    import uvicorn

    uvicorn.run("server.main:app", host=host, port=port)


if __name__ == "__main__":
    main()
