"""All environment settings in one place. Secrets are never logged or repr'd."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

AGENT_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = AGENT_ROOT / ".env"  # optional local file; tests point this elsewhere


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _list(name: str) -> tuple[str, ...]:
    raw = os.environ.get(name, "")
    return tuple(p.strip().rstrip("/") for p in raw.split(",") if p.strip())


DEFAULT_MAX_MESSAGE_CHARS = 800  # the ONE default for the chat message limit (MAX_MESSAGE_CHARS)
TRUSTED_PROXIES = ("none", "fly", "cloudflare")


THINKING_LEVELS = ("minimal", "low", "medium", "high", "default")
DEFAULT_THINKING_LEVEL = "low"


def _thinking_level(raw: str) -> str:
    """Gemini 3 thinking level. "default" sends no thinking config (the model's own default, which
    for Flash thinks a lot: slow and costly). Unknown or empty values fall back to the default."""
    value = raw.strip().lower()
    return value if value in THINKING_LEVELS else DEFAULT_THINKING_LEVEL


def _trusted_proxy(raw: str) -> str:
    """Unknown or empty values fall back to "none": never trust a client-IP header by accident."""
    value = raw.strip().lower()
    return value if value in TRUSTED_PROXIES else "none"


@dataclass(frozen=True)
class Settings:
    google_api_key: str = field(default="", repr=False)  # secret: excluded from repr
    model_name: str = "gemini-3.5-flash"
    env: str = "dev"  # "dev" | "production"
    allowed_origins: tuple[str, ...] = ()
    data_dir: Path = AGENT_ROOT / "data" / "businesses"
    log_level: str = "INFO"
    max_llm_calls: int = 6
    max_message_chars: int = DEFAULT_MAX_MESSAGE_CHARS
    history_turns: int = 12
    max_output_tokens: int = 4096  # thinking tokens count against this cap
    thinking_level: str = DEFAULT_THINKING_LEVEL  # minimal | low | medium | high | default
    # Measured live (gemini-3.5-flash, THINKING_LEVEL=low, 63 model turns): median 8.7 s, p90 13.7 s,
    # p95 15 s, rare outliers 40-60 s and one hang. Attempt 30 s (about 2 x p90); a slower attempt is
    # cut and retried ONCE. Whole-request budget fits both attempts plus the 2 s pause:
    # 2 x 30 + 2 = 62 s < 65 s. A chat customer will not wait much longer than a minute.
    request_timeout_s: int = 65
    model_attempt_timeout_s: int = 30  # per model attempt (engine); a timed-out attempt is retried
    retry_attempts: int = 2  # MODEL_ATTEMPTS: total model attempts per turn (1 = no retry)
    trusted_proxy: str = "none"  # "none" | "fly" (Fly-Client-IP) | "cloudflare" (CF-Connecting-IP)
    rate_limit_ip_per_min: int = 20
    rate_limit_session_per_min: int = 12
    daily_ai_call_cap: int = 800
    session_ttl_s: int = 7200
    max_sessions: int = 5000
    enable_docs: bool = True

    @property
    def is_production(self) -> bool:
        return self.env == "production"

    @property
    def cors_origins(self) -> tuple[str, ...]:
        """Allow-list; http://localhost:3000 is added only outside production."""
        if self.is_production:
            return self.allowed_origins
        extra = ("http://localhost:3000",)
        return self.allowed_origins + tuple(o for o in extra if o not in self.allowed_origins)

    @property
    def has_api_key(self) -> bool:
        return bool(self.google_api_key)


def load_settings() -> Settings:
    """Read settings from the environment (call again after changing env in tests).

    ``agent/.env`` (ENV_FILE) is loaded first when it exists, so local runs need no --env-file.
    Real environment variables always win over the file (override=False)."""
    if ENV_FILE.is_file():
        load_dotenv(ENV_FILE, override=False)
    env = os.environ.get("APP_ENV", "dev").strip().lower() or "dev"
    data_dir = os.environ.get("DATA_DIR", "").strip()
    return Settings(
        google_api_key=os.environ.get("GOOGLE_API_KEY", "").strip(),
        model_name=os.environ.get("MODEL_NAME", "").strip() or "gemini-3.5-flash",
        env=env,
        allowed_origins=_list("ALLOWED_ORIGINS"),
        data_dir=Path(data_dir) if data_dir else AGENT_ROOT / "data" / "businesses",
        log_level=(os.environ.get("LOG_LEVEL", "INFO").strip().upper() or "INFO"),
        max_llm_calls=_int("MAX_LLM_CALLS", 6),
        max_message_chars=_int("MAX_MESSAGE_CHARS", DEFAULT_MAX_MESSAGE_CHARS),
        history_turns=_int("HISTORY_TURNS", 12),
        max_output_tokens=_int("MAX_OUTPUT_TOKENS", 4096),
        thinking_level=_thinking_level(os.environ.get("THINKING_LEVEL", "")),
        request_timeout_s=_int("REQUEST_TIMEOUT_S", 65),
        model_attempt_timeout_s=_int("MODEL_ATTEMPT_TIMEOUT_S", 30),
        # MODEL_ATTEMPTS; the older name RETRY_ATTEMPTS is still read when MODEL_ATTEMPTS is unset.
        retry_attempts=_int("MODEL_ATTEMPTS", _int("RETRY_ATTEMPTS", 2)),
        trusted_proxy=_trusted_proxy(os.environ.get("TRUSTED_PROXY", "")),
        rate_limit_ip_per_min=_int("RATE_LIMIT_IP_PER_MIN", 20),
        rate_limit_session_per_min=_int("RATE_LIMIT_SESSION_PER_MIN", 12),
        daily_ai_call_cap=_int("DAILY_AI_CALL_CAP", 800),
        session_ttl_s=_int("SESSION_TTL_S", 7200),
        max_sessions=_int("MAX_SESSIONS", 5000),
        enable_docs=_bool("ENABLE_DOCS", env != "production"),
    )
