"""Hardened, stateless Mattermost REST API v4 HTTP client (stdlib only)."""

from __future__ import annotations

import http.client
import json
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

MM_ID_RE = re.compile(r"\A[a-z0-9]{26}\Z")
MM_USERNAME_RE = re.compile(r"\A[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}\Z")
MM_EMOJI_RE = re.compile(r"\A[a-zA-Z0-9_+-]{1,64}\Z")
MM_CHANNEL_NAME_RE = re.compile(r"\A[a-z0-9_-]{1,64}\Z")


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


class MattermostError(Exception):
    """Error returned by Mattermost API or transport."""

    def __init__(self, message: str, *, status_code: int = 502, unauthorized: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.unauthorized = unauthorized


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all HTTP redirects so caller Bearer tokens can never leave the target host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise MattermostError(
            f"Upstream Mattermost server returned unexpected redirect (HTTP {code})",
            status_code=502,
        )


def validate_mm_id(value: Any, field_name: str) -> str:
    """Validate a standard 26-character Mattermost identifier."""
    if not isinstance(value, str) or not MM_ID_RE.fullmatch(value):
        raise ValueError(f"{field_name} must be a 26-character lowercase alphanumeric Mattermost ID")
    return value


def validate_username(value: Any, field_name: str = "username") -> str:
    if not isinstance(value, str) or _has_control_chars(value):
        raise ValueError(f"{field_name} must be a valid username string")
    cleaned = value.strip().lstrip("@")
    if cleaned in {".", ".."} or not MM_USERNAME_RE.fullmatch(cleaned):
        raise ValueError(f"{field_name} contains invalid characters")
    return cleaned


def validate_emoji_name(value: Any) -> str:
    if not isinstance(value, str) or _has_control_chars(value):
        raise ValueError("emoji_name must be a valid string")
    cleaned = value.strip().strip(":")
    if not MM_EMOJI_RE.fullmatch(cleaned):
        raise ValueError("emoji_name must contain only letters, digits, '_', '+', or '-'")
    return cleaned


def validate_channel_name(value: Any) -> str:
    if not isinstance(value, str) or _has_control_chars(value):
        raise ValueError("channel_name must contain only lowercase letters, digits, '_' or '-'")
    cleaned = value.strip()
    if not MM_CHANNEL_NAME_RE.fullmatch(cleaned):
        raise ValueError("channel_name must contain only lowercase letters, digits, '_' or '-'")
    return cleaned


def validate_bearer_token(token: str) -> str:
    """Reject empty tokens or tokens containing control/whitespace characters."""
    if not token or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in token):
        raise MattermostError("Malformed bearer token", status_code=401, unauthorized=True)
    return token


class MattermostClient:
    """Per-request stateless client forwarding only the caller's Bearer token."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = 20.0,
        max_response_bytes: int = 4_194_304,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._max_response_bytes = max_response_bytes
        handlers: list[urllib.request.BaseHandler] = [_NoRedirectHandler()]
        if ssl_context is not None:
            handlers.append(urllib.request.HTTPSHandler(context=ssl_context))
        self._opener = urllib.request.build_opener(*handlers)

    def _read_bounded(self, stream: Any) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > self._max_response_bytes:
                raise MattermostError(
                    "Mattermost response exceeded configured size limit",
                    status_code=502,
                )
            chunks.append(chunk)
        return b"".join(chunks)

    def request(
        self,
        method: str,
        api_path: str,
        *,
        token: str,
        query: dict[str, Any] | None = None,
        json_body: Any | None = None,
    ) -> Any:
        clean_token = validate_bearer_token(token)
        if not isinstance(api_path, str) or not api_path.startswith("/api/v4/"):
            raise ValueError("api_path must start with '/api/v4/'")
        if _has_control_chars(api_path) or any(
            ch.isspace() or ch in {"?", "#", "\\"} for ch in api_path
        ):
            raise ValueError("api_path contains disallowed characters")
        for segment in api_path.split("/"):
            decoded_seg = urllib.parse.unquote(segment)
            if (
                segment in {".", ".."}
                or decoded_seg in {".", ".."}
                or "/" in decoded_seg
                or "\\" in decoded_seg
            ):
                raise ValueError("api_path must not contain path-traversal segments")
        url = f"{self._base_url}{api_path}"
        if query:
            filtered = {k: str(v) for k, v in query.items() if v is not None}
            if filtered:
                url = f"{url}?{urllib.parse.urlencode(filtered)}"

        body_bytes: bytes | None = None
        headers = {
            "Authorization": f"Bearer {clean_token}",
            "Accept": "application/json",
            "User-Agent": "hybrowlabs-mattermost-mcp/0.1.0",
        }
        if json_body is not None:
            body_bytes = json.dumps(json_body, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method.upper())
        try:
            with self._opener.open(req, timeout=self._timeout) as resp:
                raw = self._read_bounded(resp)
                if not raw:
                    return {}
                try:
                    return json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise MattermostError(
                        "Mattermost returned non-JSON payload", status_code=502
                    ) from exc
        except urllib.error.HTTPError as exc:
            status = exc.code
            detail = ""
            try:
                err_raw = exc.read(8192)
                err_json = json.loads(err_raw.decode("utf-8", errors="replace"))
                if isinstance(err_json, dict) and isinstance(err_json.get("message"), str):
                    detail = err_json["message"]
            except Exception:
                detail = ""
            finally:
                exc.close()
            if status == 401:
                raise MattermostError(
                    detail or "Mattermost authentication required or token expired",
                    status_code=401,
                    unauthorized=True,
                ) from None
            msg = f"Mattermost API error (HTTP {status})"
            if detail:
                msg = f"{msg}: {detail}"
            raise MattermostError(msg, status_code=status) from None
        except MattermostError:
            raise
        except TimeoutError:
            raise MattermostError("Timed out calling Mattermost server", status_code=504) from None
        except urllib.error.URLError as exc:
            raise MattermostError(
                f"Failed to reach Mattermost server: {exc.reason}", status_code=502
            ) from None
        except (http.client.HTTPException, OSError):
            raise MattermostError(
                "Upstream Mattermost connection error", status_code=502
            ) from None

    def get_me(self, token: str) -> dict[str, Any]:
        data = self.request("GET", "/api/v4/users/me", token=token)
        if not isinstance(data, dict) or not data.get("id"):
            raise MattermostError("Unexpected /users/me response", status_code=502)
        return data
