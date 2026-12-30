"""Configuration for the PinBridge MCP server."""

import ipaddress
import logging
import re
from functools import lru_cache
from urllib.parse import urlsplit

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DNS_HOST = re.compile(rf"{_DNS_LABEL}(?:\.{_DNS_LABEL})*")
_IPV4_HOST = re.compile(r"(?:\d{1,3}\.){3}\d{1,3}")

# Slugs the API reports and that PINBRIDGE_MCP_MIN_PLAN may name. A typo must fail
# at startup rather than rank as the lowest plan and let every workspace through.
KNOWN_PLANS = frozenset(
    {"playground", "free", "explorer", "starter", "growth", "pro", "enterprise"}
)


class Settings(BaseSettings):
    """Environment-backed server settings."""

    model_config = SettingsConfigDict(
        env_prefix="PINBRIDGE_MCP_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    public_base_url: str = "http://127.0.0.1:57289"
    pinbridge_base_url: str = "https://api.pinbridge.io"
    # The PinBridge web app, for links people open (connect Pinterest, pricing).
    app_base_url: str = "https://app.pinbridge.io"
    pinbridge_api_key: str | None = None
    verify_incoming_api_keys: bool = True
    auth_cache_ttl_seconds: int = 60
    host: str = "127.0.0.1"
    port: int = 57289
    streamable_http_path: str = "/"
    enable_write_tools: bool = False
    log_level: str = "INFO"
    min_plan: str = "free"

    @field_validator("min_plan", mode="before")
    @classmethod
    def _known_min_plan(cls, value: object) -> str:
        if not isinstance(value, str):
            raise ValueError("min_plan must be a plan name")
        normalized = value.strip().lower()
        if normalized not in KNOWN_PLANS:
            allowed = ", ".join(sorted(KNOWN_PLANS))
            raise ValueError(f"min_plan must be one of: {allowed}")
        return normalized

    # Weekly assistant-request quota, counted per tool call through the API (db-backed)
    enable_quota: bool = True

    # Google Connected Console domain check, served at /.well-known/google-connected-apps.
    # Comma-separated tokens from the console's google-connected-apps.json. Empty = 404.
    google_connected_apps_tokens: str = ""

    # Browser origins allowed to call the MCP endpoint, besides public_base_url itself.
    # Comma-separated http(s) origins (scheme://host[:port], no path or wildcard).
    # Blank and invalid entries are ignored. The SDK answers 403 "Invalid Origin header"
    # to any other Origin. Hosted assistants such as Grok send theirs.
    allowed_origins: str = (
        "https://grok.com,https://claude.ai,https://chatgpt.com,https://chat.openai.com"
    )

    @property
    def normalized_public_base_url(self) -> str:
        return self.public_base_url.rstrip("/")

    @property
    def normalized_app_base_url(self) -> str:
        return self.app_base_url.rstrip("/")

    @property
    def allowed_origin_list(self) -> list[str]:
        extras: list[str] = []
        for raw in self.allowed_origins.split(","):
            # Strip before the empty check so " ", "/" and " / " are dropped, not kept.
            entry = raw.strip().rstrip("/")
            if not entry:
                continue
            origin = _canonical_http_origin(entry)
            if origin is None:
                logger.warning("allowed_origin_skipped entry=%s", entry)
                continue
            extras.append(origin)
        return list(dict.fromkeys([self.normalized_public_base_url, *extras]))

    @property
    def google_connected_apps_token_list(self) -> list[str]:
        return [t.strip() for t in self.google_connected_apps_tokens.split(",") if t.strip()]


def _valid_origin_host(host: str) -> bool:
    if ":" in host:
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return False
        return True
    if _IPV4_HOST.fullmatch(host):
        return all(0 <= int(part) <= 255 for part in host.split("."))
    return _DNS_HOST.fullmatch(host) is not None


def _canonical_http_origin(value: str) -> str | None:
    """Return ``scheme://host[:port]`` or None.

    Only http and https are accepted. A path, query, userinfo, wildcard or ``*``
    is rejected so the allowlist cannot be widened by a loose pattern.
    """
    if "*" in value or any(char.isspace() for char in value):
        return None
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"}:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if parts.path or parts.query or parts.fragment:
        return None
    try:
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if host is None or not _valid_origin_host(host):
        return None
    if port is not None and not 1 <= port <= 65535:
        return None
    rendered = f"[{host}]" if ":" in host else host
    if port is None:
        return f"{parts.scheme}://{rendered}"
    return f"{parts.scheme}://{rendered}:{port}"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
