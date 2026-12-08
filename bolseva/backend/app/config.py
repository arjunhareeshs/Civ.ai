"""Typed settings from the project's single .env (bolseva/.env); real environment variables win.

Database: DATABASE_URL (Supabase / Postgres). Empty = SQLite file in DATA_DIR (offline dev, tests).

Files live under DATA_DIR (default backend/data, /data in Docker):

    data/
      users/<user_id>/                  the user's folder (ARTIFACTS_DIR)
        uploads/<artifact_id>             images and PDFs the user uploaded (encrypted)
        sessions/active/<sid>/            files made during a conversation
        sessions/completed/<date>/<sid>/  archived when the conversation ends (+ manifest.json)
      cache/                            LLM + search response caches, credit/usage counters
      vault.key                         dev-only Fernet key (set VAULT_KEY in production)
      agent.sqlite                      only when DATABASE_URL is empty
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_DIR = BACKEND_DIR.parent
REPO_DIR = PROJECT_DIR.parent
# One .env at the repository root (next to docker-compose.yml); bolseva/.env still works. Later wins.
ENV_FILES = (PROJECT_DIR / ".env", REPO_DIR / ".env")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ENV_FILES, env_file_encoding="utf-8", extra="ignore")

    app_env: Literal["dev", "test", "prod"] = "dev"

    # LLM
    llm_provider: Literal["gemini", "mock"] = "gemini"
    gemini_api_key: SecretStr = SecretStr("")
    llm_fast_model: str = "gemini-flash-lite-latest"
    llm_smart_model: str = "gemini-flash-latest"
    llm_fast_rpm: int = 10
    llm_fast_rpd: int = 400
    llm_smart_rpm: int = 4
    llm_smart_rpd: int = 18
    llm_timeout_s: float = 12.0
    llm_max_retries: int = 2
    llm_max_concurrency: int = 4
    llm_max_output_tokens: int = 1024
    llm_temperature: float = 0.3
    llm_thinking: Literal["minimal", "low", "default"] = "minimal"
    # Tried when the fast and smart models fail (overloaded / timing out). "sarvam:<model>" ids use
    # SARVAM_API_KEY; plain ids use Gemini. Comma-separated; empty = no fallback.
    llm_fallback_models: str = "sarvam:sarvam-105b"
    llm_fallback_rpm: int = 20
    llm_fallback_rpd: int = 300
    sarvam_api_key: SecretStr = SecretStr("")
    llm_cache_enabled: bool = False
    llm_cache_ttl_s: int = 7 * 24 * 3600

    # Database: Postgres (Supabase) when set, else SQLite at agent_db_path.
    database_url: SecretStr = SecretStr("")
    database_schema: str = "bolseva"   # own schema: not exposed by Supabase's public REST API
    database_pool_max: int = 10

    # Storage (see module docstring). Empty paths are derived from data_dir.
    data_dir: Path = BACKEND_DIR / "data"
    llm_state_dir: Path | None = None
    agent_db_path: Path | None = None
    artifacts_dir: Path | None = None
    downloads_dir: Path | None = None
    vault_key: SecretStr = SecretStr("")  # Fernet key; empty in dev = auto-created key file
    upload_max_mb: int = 10
    # Sessions with no activity for this long are completed and archived (0 = never).
    session_idle_timeout_s: int = 2 * 3600

    # LiveKit (voice rooms). The backend creates rooms and hands the browser a join token.
    livekit_url: str = "ws://127.0.0.1:7880"          # how the backend reaches LiveKit
    livekit_public_url: str = ""                       # how the browser reaches it (default: livekit_url)
    livekit_api_key: str = ""
    livekit_api_secret: SecretStr = SecretStr("")

    # Agent
    # Exact private hosts the browser may open in dev (local mock sites), comma-separated.
    # Official domains are governed by app/knowledge/domains.yaml, not here.
    agent_dev_hosts: str = ""
    agent_helpline: str = ""  # optional fallback; the official helpline from research is preferred
    # ReAct loop (app/agent/loop.py)
    agent_max_steps: int = 10  # reason->act->observe iterations per user turn
    agent_plan_model: Literal["fast", "smart"] = "smart"  # model tier that picks the next tool
    agent_plan_temperature: float = 0.1
    agent_plan_max_tokens: int = 900
    agent_digest_model: Literal["fast", "smart"] = "fast"  # turns search results into a Procedure
    agent_packet_tokens: int = 1800  # context packet budget per planning call
    agent_lease_ttl_s: float = 30.0  # per-task runtime lease (renewed by a heartbeat while a turn runs)
    agent_llm_timeout_s: float = 60.0  # one planning / digest LLM call
    agent_tool_timeout_s: float = 45.0  # one browser action, observation or screenshot
    agent_search_timeout_s: float = 90.0  # one research call (search + page extraction)
    agent_approval_ttl_s: int = 300  # how long a submit/domain approval stays valid
    agent_retry_delay_s: int = 60  # retry a turn after the LLM was unavailable
    agent_follow_up_delay_s: int = 24 * 3600  # status check after a reference number is issued

    # Browser / live mode
    browser_headless: bool = True  # false = a visible Chromium window (live mode on this machine)
    browser_slow_mo_ms: int = 0  # slow each action down so people can follow it in live mode

    # Search (Tavily)
    tavily_api_key: SecretStr = SecretStr("")
    tavily_monthly_credits: int = 900  # free plan is 1,000/month; stop before it
    search_cache_ttl_s: int = 3 * 24 * 3600

    # API server
    api_host: str = "127.0.0.1"
    api_port: int = 8000

    @model_validator(mode="after")
    def _derive_paths(self) -> "Settings":
        self.llm_state_dir = self.llm_state_dir or self.data_dir / "cache"
        self.agent_db_path = self.agent_db_path or self.data_dir / "agent.sqlite"
        self.artifacts_dir = self.artifacts_dir or self.data_dir / "users"
        self.downloads_dir = self.downloads_dir or self.data_dir / "downloads"
        self.livekit_public_url = self.livekit_public_url or self.livekit_url
        return self

    @property
    def vault_key_file(self) -> Path:
        return self.data_dir / "vault.key"

    def database_dsn(self) -> str | None:
        url = self.database_url.get_secret_value().strip()
        return url or None

    def livekit_ready(self) -> bool:
        return bool(self.livekit_api_key and len(self.livekit_api_secret.get_secret_value()) >= 32)

    def dev_hosts(self) -> list[str]:
        return [d.strip() for d in self.agent_dev_hosts.split(",") if d.strip()]

    def llm_fallbacks(self) -> list[str]:
        return [m.strip() for m in self.llm_fallback_models.split(",") if m.strip()]

    def sarvam_key(self) -> str | None:
        k = self.sarvam_api_key.get_secret_value().strip()
        return None if not k or k.startswith("your-") else k

    def tavily_key(self) -> str | None:
        k = self.tavily_api_key.get_secret_value().strip()
        return None if not k or k.startswith("your-") else k

    def gemini_key_opt(self) -> str | None:
        key = self.gemini_api_key.get_secret_value().strip()
        return None if not key or key.startswith("your-") else key

    def features(self) -> dict[str, bool]:
        """Which features have their keys. The app runs without any; each feature says what it needs."""
        return {
            "ai": self.llm_provider == "mock" or bool(self.gemini_key_opt() or self.sarvam_key()),
            "search": bool(self.tavily_key()),
            "voice": bool(self.sarvam_key()) and self.livekit_ready(),
        }

    def gemini_key(self) -> str:
        key = self.gemini_api_key.get_secret_value().strip()
        if not key or key.startswith("your-"):
            raise RuntimeError(
                "GEMINI_API_KEY is not set. Put your key in the project's .env "
                "(or set LLM_PROVIDER=mock to run offline)."
            )
        return key


@lru_cache
def get_settings() -> Settings:
    return Settings()
