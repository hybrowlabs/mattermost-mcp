"""Environment-driven configuration and validation for mattermost-mcp."""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlparse

DEFAULT_BIND = "127.0.0.1"
DEFAULT_PORT = 8080
DEFAULT_MCP_PATH = "/mcp"
DEFAULT_TIMEOUT_SECONDS = 20.0
DEFAULT_MAX_REQUEST_BYTES = 262_144  # 256 KiB
DEFAULT_MAX_RESPONSE_BYTES = 4_194_304  # 4 MiB
DEFAULT_MAX_CONCURRENT_REQUESTS = 32
DEFAULT_RESOURCE_NAME = "Mattermost MCP Server"


def _has_disallowed_url_chars(value: str) -> bool:
    return any(
        ch.isspace() or ch in {'"', "\\"} or ord(ch) < 0x20 or ord(ch) == 0x7F
        for ch in value
    )


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    lowered = value.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean value: {value!r}")


def _validate_base_url(raw: str, name: str, *, allow_http: bool) -> str:
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        raise ValueError(f"{name} is required")
    if _has_disallowed_url_chars(cleaned):
        raise ValueError(f"{name} contains disallowed characters")
    parsed = urlparse(cleaned)
    allowed_schemes = ("https", "http") if allow_http else ("https",)
    if parsed.scheme not in allowed_schemes:
        expected = "https:// or http://" if allow_http else "https://"
        raise ValueError(f"{name} must use {expected}")
    if not parsed.netloc or parsed.username or parsed.password:
        raise ValueError(f"{name} must be a plain origin/base URL without embedded credentials")
    if parsed.params or parsed.query or parsed.fragment:
        raise ValueError(f"{name} must not include path parameters, query parameters, or fragments")
    return cleaned


def _normalize_path(raw: str, name: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError(f"{name} must not be empty")
    if _has_disallowed_url_chars(cleaned):
        raise ValueError(f"{name} contains disallowed characters")
    if not cleaned.startswith("/"):
        raise ValueError(f"{name} must start with '/'")
    if "?" in cleaned or "#" in cleaned or ";" in cleaned or ".." in cleaned:
        raise ValueError(f"{name} must be a clean URL path")
    if len(cleaned) > 1:
        cleaned = cleaned.rstrip("/")
    return cleaned


def _origin_of(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}".lower()


@dataclass(frozen=True)
class Config:
    """Validated runtime settings for the Mattermost MCP HTTP server."""

    mm_external_url: str
    mm_internal_url: str
    public_url: str
    mcp_path: str = DEFAULT_MCP_PATH
    bind: str = DEFAULT_BIND
    port: int = DEFAULT_PORT
    read_only: bool = False
    track_ai_generated: bool = True
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES
    max_concurrent_requests: int = DEFAULT_MAX_CONCURRENT_REQUESTS
    allowed_origins: tuple[str, ...] = ()
    resource_name: str = DEFAULT_RESOURCE_NAME
    oauth_scopes: tuple[str, ...] = ("user",)

    @property
    def resource_url(self) -> str:
        return f"{self.public_url}{self.mcp_path}"

    @property
    def resource_metadata_path(self) -> str:
        return f"/.well-known/oauth-protected-resource{self.mcp_path}"

    @property
    def resource_metadata_url(self) -> str:
        return f"{self.public_url}{self.resource_metadata_path}"

    @property
    def effective_allowed_origins(self) -> frozenset[str]:
        origins = {_origin_of(self.mm_external_url), _origin_of(self.public_url)}
        for item in self.allowed_origins:
            origins.add(item.lower())
        return frozenset(origins)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Config:
        source = os.environ if env is None else env
        allow_insecure_http = _parse_bool(source.get("MM_MCP_ALLOW_INSECURE_HTTP"), False)

        mm_external_url = _validate_base_url(
            source.get("MM_EXTERNAL_URL", ""),
            "MM_EXTERNAL_URL",
            allow_http=allow_insecure_http,
        )

        raw_internal = source.get("MM_INTERNAL_URL", "").strip()
        if raw_internal:
            # Cluster-internal traffic (e.g. http://mattermost:8065) may use HTTP.
            mm_internal_url = _validate_base_url(raw_internal, "MM_INTERNAL_URL", allow_http=True)
        else:
            mm_internal_url = mm_external_url

        raw_public = source.get("MM_MCP_PUBLIC_URL", "").strip()
        if raw_public:
            public_url = _validate_base_url(
                raw_public,
                "MM_MCP_PUBLIC_URL",
                allow_http=allow_insecure_http,
            )
        else:
            public_url = mm_external_url

        mcp_path = _normalize_path(source.get("MM_MCP_PATH", DEFAULT_MCP_PATH), "MM_MCP_PATH")
        bind = source.get("MM_MCP_BIND", DEFAULT_BIND).strip() or DEFAULT_BIND

        try:
            port = int(source.get("MM_MCP_PORT", str(DEFAULT_PORT)))
        except ValueError as exc:
            raise ValueError("MM_MCP_PORT must be an integer") from exc
        if not (1 <= port <= 65535):
            raise ValueError("MM_MCP_PORT must be between 1 and 65535")

        try:
            timeout_seconds = float(
                source.get("MM_MCP_TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT_SECONDS))
            )
        except ValueError as exc:
            raise ValueError("MM_MCP_TIMEOUT_SECONDS must be a number") from exc
        if timeout_seconds <= 0 or timeout_seconds > 120:
            raise ValueError("MM_MCP_TIMEOUT_SECONDS must be in (0, 120]")

        try:
            max_request_bytes = int(
                source.get("MM_MCP_MAX_REQUEST_BYTES", str(DEFAULT_MAX_REQUEST_BYTES))
            )
            max_response_bytes = int(
                source.get("MM_MCP_MAX_RESPONSE_BYTES", str(DEFAULT_MAX_RESPONSE_BYTES))
            )
        except ValueError as exc:
            raise ValueError("Max byte settings must be integers") from exc
        if max_request_bytes < 1024 or max_request_bytes > 4_194_304:
            raise ValueError("MM_MCP_MAX_REQUEST_BYTES must be between 1024 and 4194304")
        if max_response_bytes < 4096 or max_response_bytes > 33_554_432:
            raise ValueError("MM_MCP_MAX_RESPONSE_BYTES must be between 4096 and 33554432")

        try:
            max_concurrent_requests = int(
                source.get(
                    "MM_MCP_MAX_CONCURRENT_REQUESTS", str(DEFAULT_MAX_CONCURRENT_REQUESTS)
                )
            )
        except ValueError as exc:
            raise ValueError("MM_MCP_MAX_CONCURRENT_REQUESTS must be an integer") from exc
        if not (1 <= max_concurrent_requests <= 256):
            raise ValueError("MM_MCP_MAX_CONCURRENT_REQUESTS must be between 1 and 256")

        raw_origins = source.get("MM_MCP_ALLOWED_ORIGINS", "")
        allowed_origins: list[str] = []
        for entry in raw_origins.split(","):
            trimmed = entry.strip()
            if not trimmed:
                continue
            validated = _validate_base_url(trimmed, "MM_MCP_ALLOWED_ORIGINS", allow_http=True)
            allowed_origins.append(_origin_of(validated))

        raw_scopes = source.get("MM_MCP_OAUTH_SCOPES", "user")
        scopes = tuple(s.strip() for s in raw_scopes.split() if s.strip()) or ("user",)

        resource_name = source.get("MM_MCP_RESOURCE_NAME", DEFAULT_RESOURCE_NAME).strip()
        if not resource_name:
            resource_name = DEFAULT_RESOURCE_NAME

        return cls(
            mm_external_url=mm_external_url,
            mm_internal_url=mm_internal_url,
            public_url=public_url,
            mcp_path=mcp_path,
            bind=bind,
            port=port,
            read_only=_parse_bool(source.get("MM_MCP_READ_ONLY"), False),
            track_ai_generated=_parse_bool(source.get("MM_MCP_TRACK_AI_GENERATED"), True),
            timeout_seconds=timeout_seconds,
            max_request_bytes=max_request_bytes,
            max_response_bytes=max_response_bytes,
            max_concurrent_requests=max_concurrent_requests,
            allowed_origins=tuple(allowed_origins),
            resource_name=resource_name,
            oauth_scopes=scopes,
        )
