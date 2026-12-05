"""
ProblemPilot AI — Application Configuration
Unified AI product combining Problem2Project AI and ProblemPilot AI.
"""
import json
import os
import secrets
from pathlib import Path
from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings
from typing import Optional, List, Union


# Generate fallback secret key if none provided
_FALLBACK_SECRET = secrets.token_urlsafe(32)
_PLACEHOLDER_SECRETS = {
    "",
    "CHANGE_ME_GENERATE_A_RANDOM_SECRET_KEY",
    "your-secret-key",
    "changeme",
    "secret",
}


class Settings(BaseSettings):
    # Application
    APP_NAME: str = "ProblemPilot AI"
    APP_ENV: str = "development"  # development | testing | staging | production
    DEBUG: bool = True
    HOST: str = "127.0.0.1"
    PORT: int = 8000

    # Public / Deployment URLs & Proxy Governance
    FRONTEND_URL: str = "http://localhost:3000"
    BACKEND_PUBLIC_URL: Optional[str] = None
    RENDER_EXTERNAL_URL: Optional[str] = None  # Auto-injected by Render Web Services
    TRUST_PROXY_HEADERS: bool = False
    SERVE_LEGACY_FRONTEND: bool = True

    # Security
    SECRET_KEY: str = _FALLBACK_SECRET
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24  # 24 hours
    ALGORITHM: str = "HS256"
    COOKIE_SECURE: bool = False
    CORS_ORIGINS: Union[List[str], str] = [
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://localhost:3000",
        "http://localhost:5173",
        "http://localhost:8501",
    ]

    # Distributed Cache / Rate Limiting (Optional)
    REDIS_URL: Optional[str] = None

    # AI Provider
    AI_PROVIDER: str = "openrouter"  # openrouter | google | anthropic
    OPENROUTER_API_KEY: Optional[str] = None
    OPENROUTER_MODEL: str = "meta-llama/llama-3.3-70b-instruct"
    GOOGLE_API_KEY: Optional[str] = None
    GEMINI_API_KEY: Optional[str] = None
    GOOGLE_AI_STUDIO_API_KEY: Optional[str] = None
    GEMINI_MODEL: str = "gemini-2.0-flash"
    ANTHROPIC_API_KEY: Optional[str] = None

    # Web Search
    SEARCH_PROVIDER: str = "auto"  # auto | serper | brave | google_custom
    SEARCH_API_KEY: Optional[str] = None
    SEARCH_ENGINE_ID: Optional[str] = None
    SERPER_API_KEY: Optional[str] = None
    BRAVE_SEARCH_API_KEY: Optional[str] = None
    GOOGLE_SEARCH_API_KEY: Optional[str] = None
    GOOGLE_SEARCH_ENGINE_ID: Optional[str] = None

    # GitHub Integration
    GITHUB_CLIENT_ID: Optional[str] = None
    GITHUB_CLIENT_SECRET: Optional[str] = None
    GITHUB_REDIRECT_URI: str = "http://localhost:8000/api/integrations/github/callback"
    GITHUB_OAUTH_STATE_SECRET: Optional[str] = None
    GITHUB_TOKEN_ENCRYPTION_KEY: Optional[str] = None
    GITHUB_PERSONAL_ACCESS_TOKEN: Optional[str] = None

    # Cloud Hosting Providers
    VERCEL_TOKEN: Optional[str] = None
    VERCEL_TEAM_ID: Optional[str] = None
    VERCEL_PROJECT_ID: Optional[str] = None
    RENDER_API_KEY: Optional[str] = None
    RENDER_SERVICE_ID: Optional[str] = None

    # Execution & Isolation
    EXECUTION_MODE: str = "auto"  # "docker" | "local_dev" | "auto"
    EXECUTION_TIMEOUT_SECONDS: int = 30
    EXECUTION_MAX_RETRIES: int = 3
    MAX_MEMORY_MB: int = 512
    CONTAINER_CPU_LIMIT: float = 0.5
    CONTAINER_PIDS_LIMIT: int = 64
    CONTAINER_IMAGE: str = "python:3.11-slim"
    ALLOW_INSECURE_LOCAL_FALLBACK: bool = False

    # Paths
    BASE_DIR: Path = Path(__file__).resolve().parent.parent
    DATA_DIR: Path = Path(__file__).resolve().parent.parent / "data"
    SANDBOX_DIR: Path = Path(__file__).resolve().parent.parent / "data" / "sandboxes"

    # Database
    DATABASE_URL: str = f"sqlite+aiosqlite:///{(Path(__file__).resolve().parent.parent / 'data' / 'problem2project.db').as_posix()}"
    DATABASE_POOL_SIZE: int = 5
    DATABASE_MAX_OVERFLOW: int = 10
    DATABASE_POOL_RECYCLE: int = 300
    DATABASE_SSL: Optional[bool] = None

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8", "extra": "ignore"}

    @field_validator("CORS_ORIGINS", mode="after")
    @classmethod
    def _parse_cors_origins(cls, v: Union[List[str], str]) -> List[str]:
        if isinstance(v, list):
            return [str(item).strip().rstrip("/") for item in v if str(item).strip()]
        raw = (v or "").strip()
        if not raw:
            return []
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [str(item).strip().rstrip("/") for item in parsed if str(item).strip()]
            except json.JSONDecodeError:
                pass
        return [item.strip().rstrip("/") for item in raw.split(",") if item.strip()]

    @model_validator(mode="after")
    def _apply_environment_defaults(self) -> "Settings":
        if self.is_production:
            if "DEBUG" not in self.model_fields_set:
                self.DEBUG = False
            if "HOST" not in self.model_fields_set:
                self.HOST = "0.0.0.0"
            if "TRUST_PROXY_HEADERS" not in self.model_fields_set:
                self.TRUST_PROXY_HEADERS = True
            if "COOKIE_SECURE" not in self.model_fields_set:
                self.COOKIE_SECURE = True
            if "SERVE_LEGACY_FRONTEND" not in self.model_fields_set:
                self.SERVE_LEGACY_FRONTEND = False
        else:
            if "SERVE_LEGACY_FRONTEND" not in self.model_fields_set:
                self.SERVE_LEGACY_FRONTEND = True

        public_backend = (self.BACKEND_PUBLIC_URL or self.RENDER_EXTERNAL_URL or "").strip().rstrip("/")
        if public_backend and "GITHUB_REDIRECT_URI" not in self.model_fields_set:
            self.GITHUB_REDIRECT_URI = f"{public_backend}/api/integrations/github/callback"
        return self

    @property
    def is_production(self) -> bool:
        return (self.APP_ENV or "").strip().lower() in ("production", "prod")

    @property
    def effective_cors_origins(self) -> List[str]:
        origins = list(self.CORS_ORIGINS) if isinstance(self.CORS_ORIGINS, list) else []
        for candidate in (self.FRONTEND_URL, self.BACKEND_PUBLIC_URL, self.RENDER_EXTERNAL_URL):
            cleaned = (candidate or "").strip().rstrip("/")
            if cleaned and cleaned.startswith(("http://", "https://")) and cleaned not in origins:
                origins.append(cleaned)
        seen = set()
        result: List[str] = []
        for origin in origins:
            if origin == "*" or origin in seen:
                continue
            seen.add(origin)
            result.append(origin)
        return result

    def setup_directories(self):
        """Create necessary directories on startup."""
        self.DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.SANDBOX_DIR.mkdir(parents=True, exist_ok=True)

    def validate_production_security(self) -> None:
        """Fail closed in production if persistent, separated cryptographic keys are missing."""
        if not self.is_production:
            return
        errors = []
        secret = (self.SECRET_KEY or "").strip()
        if not secret or secret == _FALLBACK_SECRET or secret in _PLACEHOLDER_SECRETS or len(secret) < 32:
            errors.append("Persistent SECRET_KEY (>=32 chars) must be configured in production.")
        enc_key = (self.GITHUB_TOKEN_ENCRYPTION_KEY or "").strip()
        if not enc_key or len(enc_key) < 16:
            errors.append("Separate persistent GITHUB_TOKEN_ENCRYPTION_KEY must be configured in production.")
        state_secret = (self.GITHUB_OAUTH_STATE_SECRET or "").strip()
        if not state_secret or len(state_secret) < 16:
            errors.append("Separate persistent GITHUB_OAUTH_STATE_SECRET must be configured in production.")
        if len({secret, enc_key, state_secret}) < 3:
            errors.append("JWT SECRET_KEY, GITHUB_TOKEN_ENCRYPTION_KEY, and GITHUB_OAUTH_STATE_SECRET must be distinct in production.")
        if self.ALLOW_INSECURE_LOCAL_FALLBACK:
            errors.append("ALLOW_INSECURE_LOCAL_FALLBACK must be False in production.")
        if errors:
            raise RuntimeError("Production security configuration invalid: " + " ".join(errors))

    @property
    def effective_google_api_key(self) -> Optional[str]:
        """Return whichever Google / Gemini API key variable is populated."""
        return self.GOOGLE_API_KEY or self.GEMINI_API_KEY or self.GOOGLE_AI_STUDIO_API_KEY

    @property
    def ai_configured(self) -> bool:
        if self.OPENROUTER_API_KEY and self.OPENROUTER_API_KEY not in ("your-openrouter-api-key-here", ""):
            return True
        if self.effective_google_api_key and self.effective_google_api_key not in ("your-google-api-key-here", ""):
            return True
        if self.AI_PROVIDER == "anthropic":
            return bool(self.ANTHROPIC_API_KEY and self.ANTHROPIC_API_KEY not in ("your-anthropic-api-key-here", ""))
        return bool(self.OPENROUTER_API_KEY or self.effective_google_api_key or self.ANTHROPIC_API_KEY)

    @property
    def effective_serper_key(self) -> Optional[str]:
        key = self.SERPER_API_KEY or (self.SEARCH_API_KEY if self.SEARCH_PROVIDER == "serper" else None)
        if key and key not in ("your-serper-api-key-here", ""):
            return key
        return None

    @property
    def effective_brave_key(self) -> Optional[str]:
        key = self.BRAVE_SEARCH_API_KEY or (self.SEARCH_API_KEY if self.SEARCH_PROVIDER == "brave" else None)
        if key and key not in ("your-brave-api-key-here", ""):
            return key
        return None

    @property
    def effective_google_search_key(self) -> Optional[str]:
        key = self.GOOGLE_SEARCH_API_KEY or (self.SEARCH_API_KEY if self.SEARCH_PROVIDER == "google_custom" else None)
        if key and key not in ("your-search-api-key-here", ""):
            return key
        return None

    @property
    def effective_google_search_engine_id(self) -> Optional[str]:
        cx = self.GOOGLE_SEARCH_ENGINE_ID or self.SEARCH_ENGINE_ID
        if cx and cx not in ("your-search-engine-id-here", "your-google-cse-id-here", ""):
            return cx
        return None

    @property
    def search_configured(self) -> bool:
        """Returns True if any supported search provider has valid credentials."""
        if self.effective_serper_key:
            return True
        if self.effective_brave_key:
            return True
        if self.effective_google_search_key and self.effective_google_search_engine_id:
            return True
        return False

    @staticmethod
    def mask_key(key: Optional[str]) -> Optional[str]:
        """Safely mask credential for diagnostics without exposing secret."""
        if not key:
            return None
        if len(key) <= 8:
            return "***"
        return f"{key[:3]}...{key[-4:]}"

    def get_search_provider_diagnostics(self) -> dict:
        """Returns non-sensitive provider configuration status for health checks & UI."""
        return {
            "configured_mode": self.SEARCH_PROVIDER,
            "has_live_credentials": self.search_configured,
            "providers": {
                "serper": {
                    "available": bool(self.effective_serper_key),
                    "masked_key": self.mask_key(self.effective_serper_key),
                    "role": "primary_recommended",
                },
                "brave": {
                    "available": bool(self.effective_brave_key),
                    "masked_key": self.mask_key(self.effective_brave_key),
                    "role": "secondary_recommended",
                },
                "google_custom": {
                    "available": bool(self.effective_google_search_key and self.effective_google_search_engine_id),
                    "masked_key": self.mask_key(self.effective_google_search_key),
                    "engine_id_configured": bool(self.effective_google_search_engine_id),
                    "role": "optional_legacy",
                },
            },
        }

    @property
    def github_configured(self) -> bool:
        return bool(self.GITHUB_CLIENT_ID and self.GITHUB_CLIENT_SECRET)

    @property
    def vercel_configured(self) -> bool:
        return bool(self.VERCEL_TOKEN and self.VERCEL_TOKEN not in ("your-vercel-token-here", ""))

    @property
    def render_configured(self) -> bool:
        return bool(self.RENDER_API_KEY and self.RENDER_API_KEY not in ("your-render-api-key-here", ""))

    def get_missing_github_oauth_vars(self) -> List[str]:
        """Return list of missing required GitHub OAuth configuration variables."""
        missing = []
        if not self.GITHUB_CLIENT_ID:
            missing.append("GITHUB_CLIENT_ID")
        if not self.GITHUB_CLIENT_SECRET:
            missing.append("GITHUB_CLIENT_SECRET")
        if not self.GITHUB_REDIRECT_URI:
            missing.append("GITHUB_REDIRECT_URI")
        return missing

    def get_missing_vercel_vars(self) -> List[str]:
        """Return list of missing required Vercel configuration variables."""
        missing = []
        if not self.VERCEL_TOKEN or self.VERCEL_TOKEN in ("your-vercel-token-here", ""):
            missing.append("VERCEL_TOKEN")
        return missing


settings = Settings()
