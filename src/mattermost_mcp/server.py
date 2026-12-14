"""Stateless Streamable-HTTP MCP server with RFC 9728 OAuth 2.0 discovery."""

from __future__ import annotations

import json
import logging
import signal
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from . import __version__
from .client import MattermostClient, MattermostError
from .config import Config
from .tools import enabled_tools

SUPPORTED_PROTOCOL_VERSIONS = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
DEFAULT_PROTOCOL_VERSION = "2025-06-18"

logger = logging.getLogger("mattermost_mcp")


def extract_bearer_token(header_value: str | None) -> str | None:
    """Extract Bearer token from Authorization header (case-insensitive scheme)."""
    if not header_value:
        return None
    parts = header_value.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def build_protected_resource_metadata(config: Config) -> dict[str, Any]:
    """Build RFC 9728 OAuth 2.0 Protected Resource Metadata document."""
    return {
        "resource": config.resource_url,
        "authorization_servers": [config.mm_external_url],
        "scopes_supported": list(config.oauth_scopes),
        "bearer_methods_supported": ["header"],
        "resource_name": config.resource_name,
    }


def _jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _negotiate_protocol_version(requested: Any) -> str:
    if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
        return requested
    return DEFAULT_PROTOCOL_VERSION


def dispatch_jsonrpc(
    payload: Any,
    *,
    token: str,
    me: dict[str, Any],
    client: MattermostClient,
    config: Config,
) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 MCP message; returns None for notifications."""
    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
        return _jsonrpc_error(None, -32600, "Invalid JSON-RPC 2.0 request")

    method = payload.get("method")
    has_id = "id" in payload
    req_id = payload.get("id")
    params = payload.get("params")

    if not isinstance(method, str) or not method:
        return _jsonrpc_error(req_id if has_id else None, -32600, "Missing JSON-RPC method")

    # Notifications carry no id and expect HTTP 202 Accepted with no JSON-RPC response body.
    if not has_id:
        return None

    if params is not None and not isinstance(params, dict):
        return _jsonrpc_error(req_id, -32602, "params must be a JSON object")
    params = params or {}

    if method == "initialize":
        version = _negotiate_protocol_version(params.get("protocolVersion"))
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {
                    "name": "mattermost-mcp",
                    "version": __version__,
                },
            },
        )

    if method == "ping":
        return _jsonrpc_result(req_id, {})

    tools_map = enabled_tools(config)

    if method == "tools/list":
        return _jsonrpc_result(
            req_id,
            {"tools": [spec.to_mcp_dict() for spec in tools_map.values()]},
        )

    if method == "tools/call":
        tool_name = params.get("name")
        arguments = params.get("arguments")
        if not isinstance(tool_name, str) or not tool_name:
            return _jsonrpc_error(req_id, -32602, "Tool name must be a non-empty string")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _jsonrpc_error(req_id, -32602, "Tool arguments must be a JSON object")
        spec = tools_map.get(tool_name)
        if spec is None:
            return _jsonrpc_error(req_id, -32602, f"Unknown or disabled tool: {tool_name}")

        try:
            data = spec.handler(client, config, token, me, arguments)
            return _jsonrpc_result(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(data, ensure_ascii=False, indent=2),
                        }
                    ],
                    "structuredContent": data,
                    "isError": False,
                },
            )
        except MattermostError as exc:
            if exc.unauthorized:
                raise
            return _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": str(exc)}],
                    "isError": True,
                },
            )
        except ValueError as exc:
            return _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": f"Invalid arguments: {exc}"}],
                    "isError": True,
                },
            )

    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


class MattermostMCPServer(ThreadingHTTPServer):
    """Multi-threaded HTTP server carrying config and MattermostClient."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, config: Config, client: MattermostClient | None = None) -> None:
        self.config = config
        self.in_flight_semaphore = threading.BoundedSemaphore(config.max_concurrent_requests)
        self.mm_client = client or MattermostClient(
            config.mm_internal_url,
            timeout_seconds=config.timeout_seconds,
            max_response_bytes=config.max_response_bytes,
        )
        super().__init__((config.bind, config.port), MattermostMCPHandler)


class MattermostMCPHandler(BaseHTTPRequestHandler):
    """HTTP handler implementing Streamable HTTP MCP + RFC 9728 metadata + /healthz."""

    protocol_version = "HTTP/1.1"
    server: MattermostMCPServer  # type: ignore[assignment]

    def setup(self) -> None:
        super().setup()
        self.request.settimeout(30.0)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Never emit default stderr logs containing raw paths/headers; emit structured minimal logs.
        return

    def _clean_path(self) -> str:
        return urlparse(self.path).path

    def _origin_allowed(self) -> tuple[bool, str | None]:
        origin = self.headers.get("Origin")
        if not origin:
            return True, None
        raw = origin.strip()
        if not raw or any(
            ch.isspace() or ch in {"?", "#", ";", "\\"} or ord(ch) < 0x20 or ord(ch) == 0x7F
            for ch in raw
        ):
            return False, None
        parsed = urlparse(raw)
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not parsed.netloc
            or parsed.path
            or parsed.params
            or parsed.query
            or parsed.fragment
            or parsed.username is not None
            or parsed.password is not None
        ):
            return False, None
        try:
            _ = parsed.port
        except ValueError:
            return False, None
        if not parsed.hostname:
            return False, None
        normalized = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
        if normalized in self.server.config.effective_allowed_origins:
            return True, normalized
        return False, None

    def _send_common_security_headers(self, *, cache_control: str = "no-store") -> None:
        self.close_connection = True
        self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'")
        self.send_header("Cache-Control", cache_control)

    def _send_json(
        self,
        status: int,
        body: Any,
        *,
        extra_headers: dict[str, str] | None = None,
        cache_control: str = "no-store",
    ) -> None:
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self._send_common_security_headers(cache_control=cache_control)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _send_empty(self, status: int, *, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self._send_common_security_headers()
        self.send_header("Content-Length", "0")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()

    def _send_unauthorized(
        self,
        message: str = "Authentication required",
        *,
        error_code: str | None = None,
        origin: str | None = None,
    ) -> None:
        metadata_url = self.server.config.resource_metadata_url
        if error_code:
            challenge = f'Bearer error="{error_code}", resource_metadata="{metadata_url}"'
        else:
            challenge = f'Bearer resource_metadata="{metadata_url}"'
        headers: dict[str, str] = {"WWW-Authenticate": challenge}
        if origin:
            headers["Access-Control-Allow-Origin"] = origin
            headers["Vary"] = "Origin"
            headers["Access-Control-Expose-Headers"] = "WWW-Authenticate"
        self._send_json(
            HTTPStatus.UNAUTHORIZED,
            {"error": error_code or "unauthorized", "error_description": message},
            extra_headers=headers,
        )

    def _is_metadata_path(self, path: str) -> bool:
        cfg = self.server.config
        return path in {"/.well-known/oauth-protected-resource", cfg.resource_metadata_path}

    def _read_body(self) -> tuple[bytes | None, int | None]:
        if self.headers.get("Transfer-Encoding"):
            return None, HTTPStatus.LENGTH_REQUIRED
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return None, HTTPStatus.LENGTH_REQUIRED
        try:
            length = int(raw_len)
        except ValueError:
            return None, HTTPStatus.BAD_REQUEST
        if length < 0:
            return None, HTTPStatus.BAD_REQUEST
        if length > self.server.config.max_request_bytes:
            return None, HTTPStatus.REQUEST_ENTITY_TOO_LARGE
        return self.rfile.read(length), None

    def do_OPTIONS(self) -> None:  # noqa: N802
        path = self._clean_path()
        if self._is_metadata_path(path):
            self._send_empty(
                HTTPStatus.NO_CONTENT,
                extra_headers={
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Allow-Methods": "GET, OPTIONS",
                    "Access-Control-Allow-Headers": "Content-Type, Authorization",
                },
            )
            return

        if path == self.server.config.mcp_path:
            ok, origin = self._origin_allowed()
            if not ok:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Origin not allowed"})
                return
            headers = {
                "Access-Control-Allow-Methods": "POST, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, Authorization, Accept, MCP-Protocol-Version, Mcp-Session-Id",
            }
            if origin:
                headers["Access-Control-Allow-Origin"] = origin
                headers["Vary"] = "Origin"
            self._send_empty(HTTPStatus.NO_CONTENT, extra_headers=headers)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_GET(self) -> None:  # noqa: N802
        path = self._clean_path()
        if path == "/healthz":
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "version": __version__,
                    "read_only": self.server.config.read_only,
                },
            )
            return

        if self._is_metadata_path(path):
            self._send_json(
                HTTPStatus.OK,
                build_protected_resource_metadata(self.server.config),
                extra_headers={"Access-Control-Allow-Origin": "*"},
                cache_control="public, max-age=3600",
            )
            return

        if path == self.server.config.mcp_path:
            ok, _ = self._origin_allowed()
            if not ok:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Origin not allowed"})
                return
            # Stateless Streamable HTTP server: no server-initiated SSE stream.
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"error": "Method not allowed; use POST for MCP Streamable HTTP"},
                extra_headers={"Allow": "POST, DELETE, OPTIONS"},
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_DELETE(self) -> None:  # noqa: N802
        path = self._clean_path()
        if path != self.server.config.mcp_path:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return
        ok, _ = self._origin_allowed()
        if not ok:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Origin not allowed"})
            return
        # Stateless mode: closing a session is a clean no-op.
        self._send_empty(HTTPStatus.OK)

    def do_POST(self) -> None:  # noqa: N802
        started = time.monotonic()
        path = self._clean_path()
        if not self.server.in_flight_semaphore.acquire(blocking=False):
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"error": "Server busy; too many concurrent requests"},
            )
            return

        cors_headers: dict[str, str] = {}
        try:
            if path != self.server.config.mcp_path:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return

            ok, origin = self._origin_allowed()
            if not ok:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Origin not allowed"})
                return

            if origin:
                cors_headers["Access-Control-Allow-Origin"] = origin
                cors_headers["Vary"] = "Origin"

            token = extract_bearer_token(self.headers.get("Authorization"))
            if not token:
                self._send_unauthorized("Missing Bearer token", origin=origin)
                return

            raw_body, err_status = self._read_body()
            if err_status is not None or raw_body is None:
                self._send_json(
                    err_status or HTTPStatus.BAD_REQUEST,
                    {"error": "Invalid request body"},
                    extra_headers=cors_headers,
                )
                return

            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    _jsonrpc_error(None, -32700, "Parse error"),
                    extra_headers=cors_headers,
                )
                return

            # Validate the caller's token directly against Mattermost so expired/invalid tokens
            # always receive HTTP 401 with the RFC 9728 WWW-Authenticate challenge.
            try:
                me = self.server.mm_client.get_me(token)
            except MattermostError as exc:
                if exc.unauthorized:
                    self._send_unauthorized(str(exc), error_code="invalid_token", origin=origin)
                    return
                self._send_json(
                    HTTPStatus.BAD_GATEWAY, {"error": str(exc)}, extra_headers=cors_headers
                )
                return

            try:
                if isinstance(payload, list):
                    if not payload or len(payload) > 20:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            _jsonrpc_error(None, -32600, "Invalid JSON-RPC batch size"),
                            extra_headers=cors_headers,
                        )
                        return
                    responses = []
                    for item in payload:
                        res = dispatch_jsonrpc(
                            item,
                            token=token,
                            me=me,
                            client=self.server.mm_client,
                            config=self.server.config,
                        )
                        if res is not None:
                            responses.append(res)
                    if not responses:
                        self._send_empty(HTTPStatus.ACCEPTED, extra_headers=cors_headers)
                    else:
                        self._send_json(HTTPStatus.OK, responses, extra_headers=cors_headers)
                else:
                    res = dispatch_jsonrpc(
                        payload,
                        token=token,
                        me=me,
                        client=self.server.mm_client,
                        config=self.server.config,
                    )
                    if res is None:
                        self._send_empty(HTTPStatus.ACCEPTED, extra_headers=cors_headers)
                    else:
                        self._send_json(HTTPStatus.OK, res, extra_headers=cors_headers)
            except MattermostError as exc:
                if exc.unauthorized:
                    self._send_unauthorized(str(exc), error_code="invalid_token", origin=origin)
                    return
                self._send_json(
                    HTTPStatus.BAD_GATEWAY, {"error": str(exc)}, extra_headers=cors_headers
                )
        except Exception as exc:
            logger.error("Unhandled error in POST %s: %s", path, type(exc).__name__)
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "Internal server error"},
                extra_headers=cors_headers,
            )
        finally:
            self.server.in_flight_semaphore.release()
            elapsed_ms = int((time.monotonic() - started) * 1000)
            logger.info("POST %s completed in %dms", path, elapsed_ms)


def serve(config: Config) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )
    httpd = MattermostMCPServer(config)
    logger.info(
        "mattermost-mcp %s listening on %s:%d%s (upstream=%s, external=%s, read_only=%s)",
        __version__,
        config.bind,
        config.port,
        config.mcp_path,
        config.mm_internal_url,
        config.mm_external_url,
        config.read_only,
    )
    def _handle_sigterm(signum: int, _frame: Any) -> None:
        logger.info("Received signal %d, shutting down cleanly", signum)
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    if hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _handle_sigterm)

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
