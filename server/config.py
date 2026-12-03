"""Environment-driven configuration for the central FastAPI server."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict


def _parse_json_headers(raw: str) -> Dict[str, str]:
    raw = (raw or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return {str(k): str(v) for k, v in parsed.items()}
    except json.JSONDecodeError:
        pass
    return {}


@dataclass
class Settings:
    # Internal OpenAI-compatible LLM endpoint
    llm_base_url: str = field(
        default_factory=lambda: os.getenv("LLM_BASE_URL", "http://localhost:8001/v1").rstrip("/")
    )
    llm_api_key: str = field(default_factory=lambda: os.getenv("LLM_API_KEY", ""))
    llm_model: str = field(default_factory=lambda: os.getenv("LLM_MODEL", "internal-llm"))
    llm_timeout_sec: float = field(
        default_factory=lambda: float(os.getenv("LLM_TIMEOUT_SEC", "120"))
    )
    # Custom headers sent to the internal LLM API (JSON object string in env)
    # Supports {knox_id} placeholder in values, e.g. {"X-User-Id":"{knox_id}"}
    llm_custom_headers: Dict[str, str] = field(
        default_factory=lambda: _parse_json_headers(os.getenv("LLM_CUSTOM_HEADERS", "{}"))
    )
    # Header name used to forward each user's personal KNOX ID to the internal LLM API
    llm_knox_id_header: str = field(
        default_factory=lambda: os.getenv("LLM_KNOX_ID_HEADER", "X-Knox-Id").strip()
    )
    llm_verify_ssl: bool = field(
        default_factory=lambda: os.getenv("LLM_VERIFY_SSL", "true").lower() not in ("0", "false", "no")
    )

    # Local harness custom URL scheme (configurable by target system)
    agent_scheme: str = field(default_factory=lambda: os.getenv("AGENT_SCHEME", "myagent").strip())
    agent_version: str = field(default_factory=lambda: os.getenv("AGENT_VERSION", "1.2.0").strip())
    agent_bin_path: Path = field(
        default_factory=lambda: Path(
            os.getenv("AGENT_BIN_PATH", str(Path(__file__).resolve().parent.parent / "harness" / "agent-linux-amd64"))
        )
    )

    # Storage & server metadata
    app_title: str = field(
        default_factory=lambda: os.getenv("APP_TITLE", "DVC/SRAM2 LLM for SPICE")
    )
    db_path: Path = field(
        default_factory=lambda: Path(
            os.getenv("DB_PATH", str(Path(__file__).resolve().parent.parent / "data" / "skill_hub.db"))
        )
    )
    server_public_url: str = field(
        default_factory=lambda: os.getenv("SERVER_PUBLIC_URL", "").rstrip("/")
    )
    max_server_tool_hops: int = field(
        default_factory=lambda: int(os.getenv("MAX_SERVER_TOOL_HOPS", "5"))
    )


def get_settings() -> Settings:
    return Settings()
