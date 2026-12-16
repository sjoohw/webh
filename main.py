"""Root entry point for platforms that expect `main:app` (e.g. `uvicorn main:app`). Loads .env first."""
from pathlib import Path

from server.run import load_dotenv_file

load_dotenv_file(Path(__file__).resolve().parent / ".env")

from server.main import app  # noqa: E402,F401
