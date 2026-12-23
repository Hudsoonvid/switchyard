"""Runtime settings, read from environment variables (and an optional .env file)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _load_dotenv(path: Path) -> None:
    """Tiny .env loader so we don't need python-dotenv. Existing env wins."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


@dataclass
class Settings:
    host: str = "127.0.0.1"
    port: int = 4000
    data_dir: Path = field(default_factory=lambda: Path("./data"))
    public_url: str = ""
    admin_password: str = ""
    master_key: str = ""
    request_timeout: float = 120.0
    connect_timeout: float = 10.0
    log_prompts: bool = False
    hf_client_id: str = ""
    hf_client_secret: str = ""
    google_client_id: str = ""
    google_client_secret: str = ""

    @property
    def base_url(self) -> str:
        if self.public_url:
            return self.public_url.rstrip("/")
        host = "localhost" if self.host in ("0.0.0.0", "127.0.0.1", "::") else self.host
        return f"http://{host}:{self.port}"

    @property
    def local_url(self) -> str:
        """How programs on this machine reach the router, whatever the public URL is."""
        host = "127.0.0.1" if self.host in ("0.0.0.0", "::", "localhost") else self.host
        return f"http://{f'[{host}]' if ':' in host else host}:{self.port}"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "switchyard.db"


def load_settings(env_file: str | None = None) -> Settings:
    _load_dotenv(Path(env_file or os.environ.get("SWITCHYARD_ENV_FILE", ".env")))
    env = os.environ
    s = Settings(
        host=env.get("SWITCHYARD_HOST", "127.0.0.1"),
        port=int(env.get("SWITCHYARD_PORT", "4000")),
        data_dir=Path(env.get("SWITCHYARD_DATA_DIR", "./data")).expanduser(),
        public_url=env.get("SWITCHYARD_PUBLIC_URL", ""),
        admin_password=env.get("SWITCHYARD_ADMIN_PASSWORD", ""),
        master_key=env.get("SWITCHYARD_MASTER_KEY", ""),
        request_timeout=float(env.get("SWITCHYARD_TIMEOUT", "120")),
        connect_timeout=float(env.get("SWITCHYARD_CONNECT_TIMEOUT", "10")),
        log_prompts=env.get("SWITCHYARD_LOG_PROMPTS", "0").lower() in ("1", "true", "yes"),
        hf_client_id=env.get("HF_OAUTH_CLIENT_ID", ""),
        hf_client_secret=env.get("HF_OAUTH_CLIENT_SECRET", ""),
        google_client_id=env.get("GOOGLE_OAUTH_CLIENT_ID", ""),
        google_client_secret=env.get("GOOGLE_OAUTH_CLIENT_SECRET", ""),
    )
    s.data_dir.mkdir(parents=True, exist_ok=True)
    return s
