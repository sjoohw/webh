"""Root entry point for platforms that expect `main:app` (e.g. `uvicorn main:app`). Loads .env (or $ENV_FILE) first."""
from pathlib import Path

from server.run import env_file_path, load_dotenv_file

load_dotenv_file(env_file_path(Path(__file__).resolve().parent))

from server.main import app  # noqa: E402,F401

if __name__ == "__main__":  # `python main.py` starts the server like `python -m server.run`
    from server.run import main

    main()
