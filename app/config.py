from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path


# Vacancies published longer ago than this are skipped during collection.
# Change it here (e.g. timedelta(days=3), timedelta(hours=12)) or set to None to disable the limit.
DEFAULT_MAX_VACANCY_AGE: timedelta | None = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class Settings:
    database_url: str | None
    log_dir: Path
    http_timeout_seconds: float
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "qwen3.6:27b"
    ollama_timeout_seconds: float = 900.0
    ollama_num_ctx: int = 16384
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993
    imap_user: str | None = None
    imap_password: str | None = None
    linkedin_folder: str = "linkedin-jobs"
    linkedin_poll_seconds: float = 180.0  # Clamped to 2-5 minutes.
    linkedin_candidate_profile_id: str | None = None  # When set, new LinkedIn vacancies are scored by Ollama.
    collection_candidate_profile_id: str | None = None  # Enables the DOU and Djinni workers (every 10-15 min).

    @classmethod
    def from_environment(cls) -> "Settings":
        _load_dotenv()
        timeout = float(os.getenv("HTTP_TIMEOUT_SECONDS", "30"))
        return cls(
            database_url=os.getenv("DATABASE_URL"),
            log_dir=Path(os.getenv("LOG_DIR", "logs")),
            http_timeout_seconds=timeout,
            ollama_base_url=os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/"),
            ollama_model=os.getenv("OLLAMA_MODEL", "qwen3.6:27b"),
            ollama_timeout_seconds=float(os.getenv("OLLAMA_TIMEOUT_SECONDS", "900")),
            ollama_num_ctx=int(os.getenv("OLLAMA_NUM_CTX", "16384")),
            imap_host=os.getenv("IMAP_HOST", "imap.gmail.com"),
            imap_port=int(os.getenv("IMAP_PORT", "993")),
            imap_user=os.getenv("IMAP_USER") or None,
            imap_password=os.getenv("IMAP_PASSWORD") or None,
            linkedin_folder=os.getenv("LINKEDIN_IMAP_FOLDER", "linkedin-jobs"),
            linkedin_poll_seconds=min(300.0, max(120.0, float(os.getenv("LINKEDIN_POLL_SECONDS", "180")))),
            linkedin_candidate_profile_id=os.getenv("LINKEDIN_CANDIDATE_PROFILE_ID") or None,
            collection_candidate_profile_id=os.getenv("COLLECTION_CANDIDATE_PROFILE_ID") or os.getenv("LINKEDIN_CANDIDATE_PROFILE_ID") or None,
        )


def _load_dotenv(path: Path = Path(".env")) -> None:
    """Load a local dotenv file without overriding real process environment values."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        os.environ.setdefault(key, value)

