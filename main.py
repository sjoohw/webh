"""Root entry point for platforms that expect `main:app` (e.g. `uvicorn main:app`). Loads .env (or $ENV_FILE) first."""
from pathlib import Path

from server.run import env_file_path, load_dotenv_file

load_dotenv_file(env_file_path(Path(__file__).resolve().parent))

from server.main import app  # noqa: E402,F401
