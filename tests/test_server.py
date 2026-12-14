"""End-to-end and unit tests for mattermost-mcp (stdlib unittest / pytest compatible)."""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http import HTTPStatus
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from mattermost_mcp.client import (
    MattermostClient,
    MattermostError,
    validate_bearer_token,
    validate_channel_name,
    validate_emoji_name,
    validate_mm_id,
    validate_username,
)
from mattermost_mcp.config import Config
from mattermost_mcp.server import MattermostMCPServer

USER_A_ID = "aaaaaaaaaaaaaaaaaaaaaaaaaa"
USER_B_ID = "bbbbbbbbbbbbbbbbbbbbbbbbbb"
TEAM_ID = "tttttttttttttttttttttttttt"
CHAN_ID = "cccccccccccccccccccccccccc"
DM_CHAN_ID = "dddddddddddddddddddddddddd"
POST_ID = "pppppppppppppppppppppppppp"
REPLY_ID = "rrrrrrrrrrrrrrrrrrrrrrrrrr"

VALID_TOKEN = "oauth-token-user-a-valid"
EXPIRED_TOKEN = "oauth-token-expired"


class _MockMattermostState:
    def __init__(self) -> None:
        self.created_posts: list[dict[str, Any]] = []
        self.reactions: list[dict[str, Any]] = []
        self.pinned: list[str] = []
        self.preferences: list[dict[str, Any]] = []
        self.last_auth_headers: list[str] = []
        self.redirect_next: bool = False
        self.malformed_post_next: bool = False
        self.drop_next_post_get: bool = False
        self.drop_next_me_get: bool = False
        self.seen_paths: list[str] = []


class _MockMattermostHandler(BaseHTTPRequestHandler):
    state: _MockMattermostState

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, code: int, payload: Any) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _check_auth(self) -> bool:
        auth = self.headers.get("Authorization", "")
        self.state.last_auth_headers.append(auth)
        if self.state.redirect_next:
            self.state.redirect_next = False
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", "https://evil.example.com/steal")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False
        if auth != f"Bearer {VALID_TOKEN}":
            self._send_json(HTTPStatus.UNAUTHORIZED, {"message": "Invalid or expired session"})
            return False
        return True

    def _read_json(self) -> Any:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return None
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        self.state.seen_paths.append(path)
        if path == "/api/v4/users/me" and self.state.drop_next_me_get:
            self.state.drop_next_me_get = False
            self.close_connection = True
            return
        if not self._check_auth():
            return
        if path == f"/api/v4/posts/{POST_ID}" and self.state.drop_next_post_get:
            self.state.drop_next_post_get = False
            self.close_connection = True
            return
        if path == "/api/v4/users/me":
            self._send_json(
                200,
                {
                    "id": USER_A_ID,
                    "username": "alice",
                    "first_name": "Alice",
                    "last_name": "Smith",
                    "email": "alice@example.com",
                    "roles": "system_user",
                    "auth_data": "should-never-leak",
                },
            )
            return
        if path == "/api/v4/users/me/teams":
            self._send_json(200, [{"id": TEAM_ID, "name": "eng", "display_name": "Engineering", "type": "O"}])
            return
        if path in {"/api/v4/users/me/channels", f"/api/v4/users/me/teams/{TEAM_ID}/channels"}:
            self._send_json(
                200,
                [
                    {"id": CHAN_ID, "team_id": TEAM_ID, "name": "town-square", "display_name": "Town Square", "type": "O"},
                    {"id": DM_CHAN_ID, "team_id": "", "name": f"{USER_A_ID}__{USER_B_ID}", "display_name": "", "type": "D"},
                ],
            )
            return
        if path in {f"/api/v4/channels/{CHAN_ID}", f"/api/v4/teams/{TEAM_ID}/channels/name/town-square"}:
            self._send_json(200, {"id": CHAN_ID, "team_id": TEAM_ID, "name": "town-square", "display_name": "Town Square", "type": "O"})
            return
        if path == f"/api/v4/channels/{CHAN_ID}/posts":
            self._send_json(
                200,
                {
                    "order": [POST_ID],
                    "posts": {
                        POST_ID: {
                            "id": POST_ID,
                            "channel_id": CHAN_ID,
                            "user_id": USER_A_ID,
                            "message": "Hello team!",
                            "create_at": 1700000000000,
                        }
                    },
                },
            )
            return
        if path == f"/api/v4/posts/{POST_ID}/thread":
            self._send_json(
                200,
                {
                    "order": [POST_ID, REPLY_ID],
                    "posts": {
                        POST_ID: {"id": POST_ID, "channel_id": CHAN_ID, "user_id": USER_A_ID, "message": "Root"},
                        REPLY_ID: {"id": REPLY_ID, "channel_id": CHAN_ID, "user_id": USER_B_ID, "root_id": POST_ID, "message": "Reply"},
                    },
                },
            )
            return
        if path == f"/api/v4/posts/{POST_ID}":
            if self.state.malformed_post_next:
                self.state.malformed_post_next = False
                self._send_json(200, ["unexpected-list-instead-of-object"])
                return
            self._send_json(200, {"id": POST_ID, "channel_id": CHAN_ID, "user_id": USER_A_ID, "root_id": "", "message": "Root"})
            return
        if path == f"/api/v4/posts/{REPLY_ID}":
            self._send_json(200, {"id": REPLY_ID, "channel_id": CHAN_ID, "user_id": USER_B_ID, "root_id": POST_ID, "message": "Reply"})
            return
        if path == f"/api/v4/channels/{CHAN_ID}/pinned":
            self._send_json(200, {"order": [POST_ID], "posts": {POST_ID: {"id": POST_ID, "channel_id": CHAN_ID, "message": "Pinned", "is_pinned": True}}})
            return
        if path == f"/api/v4/users/{USER_A_ID}/posts/flagged":
            self._send_json(200, {"order": [POST_ID], "posts": {POST_ID: {"id": POST_ID, "channel_id": CHAN_ID, "message": "Saved"}}})
            return
        if path in {f"/api/v4/users/{USER_B_ID}", "/api/v4/users/username/bob"}:
            self._send_json(200, {"id": USER_B_ID, "username": "bob", "email": "bob@example.com"})
            return
        if path == f"/api/v4/channels/{CHAN_ID}/members":
            self._send_json(200, [{"user_id": USER_A_ID, "channel_id": CHAN_ID, "roles": "channel_user", "scheme_admin": False}])
            return
        self._send_json(404, {"message": f"Not found: {path}"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._check_auth():
            return
        path = self.path.split("?", 1)[0]
        body = self._read_json()
        if path in {"/api/v4/posts/search", f"/api/v4/teams/{TEAM_ID}/posts/search"}:
            self._send_json(200, {"order": [POST_ID], "posts": {POST_ID: {"id": POST_ID, "channel_id": CHAN_ID, "message": f"Found {body['terms']}"}}})
            return
        if path == "/api/v4/users/search":
            self._send_json(200, [{"id": USER_B_ID, "username": "bob"}])
            return
        if path == "/api/v4/channels/direct":
            self._send_json(200, {"id": DM_CHAN_ID, "type": "D"})
            return
        if path == "/api/v4/posts":
            self.state.created_posts.append(body)
            created = {
                "id": REPLY_ID,
                "channel_id": body["channel_id"],
                "user_id": USER_A_ID,
                "root_id": body.get("root_id", ""),
                "message": body["message"],
                "props": body.get("props", {}),
            }
            self._send_json(201, created)
            return
        if path == "/api/v4/reactions":
            self.state.reactions.append(body)
            self._send_json(200, {**body, "create_at": 1700000001000})
            return
        if path == f"/api/v4/posts/{POST_ID}/pin":
            self.state.pinned.append(POST_ID)
            self._send_json(200, {"status": "OK"})
            return
        self._send_json(404, {"message": f"Not found: {path}"})

    def do_PUT(self) -> None:  # noqa: N802
        if not self._check_auth():
            return
        path = self.path.split("?", 1)[0]
        body = self._read_json()
        if path == f"/api/v4/users/{USER_A_ID}/preferences":
            self.state.preferences.extend(body)
            self._send_json(200, {"status": "OK"})
            return
        self._send_json(404, {"message": f"Not found: {path}"})


class MattermostMCPTests(unittest.TestCase):
    def setUp(self) -> None:
        self.mm_state = _MockMattermostState()
        handler_cls = type("BoundMockMM", (_MockMattermostHandler,), {"state": self.mm_state})
        self.mm_server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.mm_port = self.mm_server.server_address[1]
        self.mm_thread = threading.Thread(target=self.mm_server.serve_forever, daemon=True)
        self.mm_thread.start()

        self.cfg = Config(
            mm_external_url="https://mattermost.example.com",
            mm_internal_url=f"http://127.0.0.1:{self.mm_port}",
            public_url="https://mattermost.example.com",
            mcp_path="/mcp",
            bind="127.0.0.1",
            port=0,
            read_only=False,
            track_ai_generated=True,
        )
        self.mcp_server = MattermostMCPServer(self.cfg)
        self.mcp_port = self.mcp_server.server_address[1]
        self.mcp_thread = threading.Thread(target=self.mcp_server.serve_forever, daemon=True)
        self.mcp_thread.start()

    def tearDown(self) -> None:
        self.mcp_server.shutdown()
        self.mcp_server.server_close()
        self.mm_server.shutdown()
        self.mm_server.server_close()

    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.mcp_port}{path}"

    def _http(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        hdrs = dict(headers or {})
        raw: bytes | None = None
        if body is not None:
            raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self._url(path), data=raw, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as exc:
            data = exc.read()
            headers_map = dict(exc.headers.items())
            exc.close()
            return exc.code, headers_map, data

    def _mcp(self, payload: Any, *, token: str | None = VALID_TOKEN) -> tuple[int, dict[str, str], Any]:
        hdrs: dict[str, str] = {}
        if token is not None:
            hdrs["Authorization"] = f"Bearer {token}"
        status, resp_headers, raw = self._http("POST", "/mcp", body=payload, headers=hdrs)
        parsed = json.loads(raw.decode("utf-8")) if raw else None
        return status, resp_headers, parsed

    def test_healthz_and_rfc9728_metadata(self) -> None:
        status, _, raw = self._http("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["status"], "ok")

        for meta_path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
            status, headers, raw = self._http("GET", meta_path)
            self.assertEqual(status, 200)
            doc = json.loads(raw)
            self.assertEqual(doc["resource"], "https://mattermost.example.com/mcp")
            self.assertEqual(doc["authorization_servers"], ["https://mattermost.example.com"])
            self.assertEqual(doc["scopes_supported"], ["user"])
            self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*")

    def test_unauthorized_returns_401_with_rfc9728_challenge(self) -> None:
        status, headers, _ = self._mcp({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, token=None)
        self.assertEqual(status, 401)
        www_auth = headers.get("WWW-Authenticate", "")
        self.assertIn(
            'resource_metadata="https://mattermost.example.com/.well-known/oauth-protected-resource/mcp"',
            www_auth,
        )
        self.assertNotIn("error=", www_auth)

        status2, headers2, _ = self._mcp({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, token=EXPIRED_TOKEN)
        self.assertEqual(status2, 401)
        www_auth2 = headers2.get("WWW-Authenticate", "")
        self.assertIn('error="invalid_token"', www_auth2)
        self.assertIn("resource_metadata=", www_auth2)

        # Allowed browser Origin on 401 receives CORS + Expose-Headers for WWW-Authenticate
        status3, headers3, _ = self._http(
            "POST",
            "/mcp",
            body={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            headers={"Origin": "https://mattermost.example.com"},
        )
        self.assertEqual(status3, 401)
        self.assertEqual(headers3.get("Access-Control-Allow-Origin"), "https://mattermost.example.com")
        self.assertEqual(headers3.get("Vary"), "Origin")
        self.assertEqual(headers3.get("Access-Control-Expose-Headers"), "WWW-Authenticate")

    def test_streamable_http_lifecycle_and_methods(self) -> None:
        status, _, body = self._mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(body["result"]["serverInfo"]["name"], "mattermost-mcp")

        # Notification returns 202 Accepted with empty body
        status, _, body = self._mcp({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(status, 202)
        self.assertIsNone(body)

        # GET /mcp returns 405 in stateless mode
        status, headers, _ = self._http("GET", "/mcp")
        self.assertEqual(status, 405)
        self.assertIn("POST", headers.get("Allow", ""))

        # DELETE /mcp returns 200
        status, _, _ = self._http("DELETE", "/mcp")
        self.assertEqual(status, 200)

        # ping
        status, _, body = self._mcp({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(status, 200)
        self.assertEqual(body["result"], {})

    def test_origin_and_size_guards(self) -> None:
        bad_origins = (
            "https://evil.example.net",
            "https://mattermost.example.com/evil",
            "https://mattermost.example.com/",
            "https://mattermost.example.com?x=1",
            "https://mattermost.example.com?",
            "https://mattermost.example.com#frag",
            "https://mattermost.example.com;p=1",
            "https://user@mattermost.example.com",
        )
        for bad_origin in bad_origins:
            status, _, _ = self._http(
                "POST",
                "/mcp",
                body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                headers={"Authorization": f"Bearer {VALID_TOKEN}", "Origin": bad_origin},
            )
            self.assertEqual(status, 403, f"Expected 403 for Origin={bad_origin!r}")

        # Allowed origin is normalized (never reflected raw)
        status, headers, _ = self._http(
            "POST",
            "/mcp",
            body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Authorization": f"Bearer {VALID_TOKEN}", "Origin": "HTTPS://MATTERMOST.EXAMPLE.COM"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "https://mattermost.example.com")
        self.assertEqual(headers.get("Vary"), "Origin")

        conn = HTTPConnection("127.0.0.1", self.mcp_port, timeout=10)
        try:
            conn.putrequest("POST", "/mcp")
            conn.putheader("Authorization", f"Bearer {VALID_TOKEN}")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(self.cfg.max_request_bytes + 10))
            conn.endheaders()
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 413)
        finally:
            conn.close()

    def test_redirect_is_refused(self) -> None:
        self.mm_state.redirect_next = True
        status, _, body = self._mcp({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(status, 502)
        self.assertIn("redirect", body["error"].lower())

    def test_all_read_and_write_tools(self) -> None:
        status, _, listed = self._mcp({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(status, 200)
        names = {t["name"] for t in listed["result"]["tools"]}
        self.assertEqual(len(names), 19)
        self.assertIn("get_me", names)
        self.assertIn("create_post", names)

        def call(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
            st, _, res = self._mcp(
                {
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments or {}},
                }
            )
            self.assertEqual(st, 200, f"HTTP status for {name}")
            self.assertFalse(res["result"]["isError"], f"Tool error for {name}: {res}")
            return res["result"]["structuredContent"]

        me = call("get_me")
        self.assertEqual(me["username"], "alice")
        self.assertNotIn("auth_data", me)

        self.assertEqual(call("list_teams")["count"], 1)
        self.assertEqual(call("list_channels", {"team_id": TEAM_ID, "types": ["O"]})["count"], 1)
        self.assertEqual(call("get_channel", {"channel_id": CHAN_ID})["name"], "town-square")
        self.assertEqual(call("get_channel", {"team_id": TEAM_ID, "channel_name": "town-square"})["id"], CHAN_ID)
        self.assertEqual(call("read_channel_posts", {"channel_id": CHAN_ID})["count"], 1)
        self.assertEqual(call("read_thread", {"post_id": POST_ID})["count"], 2)
        self.assertEqual(call("get_post", {"post_id": POST_ID})["message"], "Root")
        self.assertEqual(call("search_posts", {"terms": "deploy", "team_id": TEAM_ID})["count"], 1)
        self.assertEqual(call("list_pinned_posts", {"channel_id": CHAN_ID})["count"], 1)
        self.assertEqual(call("list_saved_posts")["count"], 1)
        self.assertEqual(call("get_user", {"username": "@bob"})["id"], USER_B_ID)
        self.assertEqual(call("search_users", {"term": "bob"})["count"], 1)
        self.assertEqual(call("list_channel_members", {"channel_id": CHAN_ID})["count"], 1)

        # Write tools
        created = call("create_post", {"channel_id": CHAN_ID, "message": "Hello world"})
        self.assertEqual(created["ai_generated_by"], USER_A_ID)
        self.assertEqual(self.mm_state.created_posts[-1]["props"]["ai_generated_by"], USER_A_ID)

        # Replying to a nested reply resolves to the original thread root_id
        call("reply_to_thread", {"post_id": REPLY_ID, "message": "Nested reply"})
        self.assertEqual(self.mm_state.created_posts[-1]["root_id"], POST_ID)

        dm = call("send_dm", {"username": "bob", "message": "Hey Bob"})
        self.assertEqual(dm["channel_id"], DM_CHAN_ID)

        rx = call("add_reaction", {"post_id": POST_ID, "emoji_name": ":thumbsup:"})
        self.assertEqual(rx["emoji_name"], "thumbsup")

        self.assertTrue(call("pin_post", {"post_id": POST_ID})["pinned"])
        self.assertTrue(call("save_post", {"post_id": POST_ID})["saved"])
        self.assertEqual(self.mm_state.preferences[-1]["category"], "flagged_post")

    def test_read_only_mode_hides_and_blocks_writes(self) -> None:
        ro_cfg = Config(
            mm_external_url="https://mattermost.example.com",
            mm_internal_url=f"http://127.0.0.1:{self.mm_port}",
            public_url="https://mattermost.example.com",
            bind="127.0.0.1",
            port=0,
            read_only=True,
        )
        ro_server = MattermostMCPServer(ro_cfg)
        ro_port = ro_server.server_address[1]
        t = threading.Thread(target=ro_server.serve_forever, daemon=True)
        t.start()
        try:
            def post(payload: Any) -> dict[str, Any]:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{ro_port}/mcp",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Authorization": f"Bearer {VALID_TOKEN}", "Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as r:
                    return json.loads(r.read().decode("utf-8"))

            listed = post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            names = {tool["name"] for tool in listed["result"]["tools"]}
            self.assertEqual(len(names), 13)
            self.assertNotIn("create_post", names)
            self.assertNotIn("send_dm", names)

            denied = post(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "create_post", "arguments": {"channel_id": CHAN_ID, "message": "blocked"}},
                }
            )
            self.assertIn("error", denied)
            self.assertEqual(denied["error"]["code"], -32602)
        finally:
            ro_server.shutdown()
            ro_server.server_close()

    def test_input_validation_blocks_path_traversal(self) -> None:
        with self.assertRaises(ValueError):
            validate_mm_id("../users/me", "channel_id")
        with self.assertRaises(ValueError):
            validate_mm_id("c" * 26 + "\n", "channel_id")
        for bad_user in (".", "..", "@..", "@.", ".hidden", "bob\n", "bob/admin"):
            with self.assertRaises(ValueError, msg=f"Expected ValueError for username={bad_user!r}"):
                validate_username(bad_user)
        with self.assertRaises(ValueError):
            validate_emoji_name("bad emoji!")
        with self.assertRaises(ValueError):
            validate_emoji_name("thumbsup\n")
        with self.assertRaises(ValueError):
            validate_channel_name("town-square\n")
        with self.assertRaises(MattermostError):
            validate_bearer_token("bad\r\nX-Injected: 1")

        for tool_name, args in (
            ("get_post", {"post_id": "../../admin"}),
            ("read_channel_posts", {"channel_id": "c" * 26 + "\n"}),
            ("get_user", {"username": "@.."}),
            ("send_dm", {"username": "@..", "message": "hello"}),
        ):
            before = len(self.mm_state.seen_paths)
            st, _, res = self._mcp(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": args},
                }
            )
            self.assertEqual(st, 200, f"HTTP status for {tool_name}")
            self.assertTrue(res["result"]["isError"], f"Expected tool error for {tool_name}")
            # Only /api/v4/users/me should be called during auth; no traversal path may reach upstream.
            new_paths = self.mm_state.seen_paths[before:]
            self.assertEqual(new_paths, ["/api/v4/users/me"])

    def test_upstream_disconnect_and_concurrency_cap(self) -> None:
        # Upstream socket drop during tool call returns clean JSON-RPC tool error (not dropped TCP socket)
        self.mm_state.drop_next_post_get = True
        st, _, res = self._mcp(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "get_post", "arguments": {"post_id": POST_ID}},
            }
        )
        self.assertEqual(st, 200)
        self.assertTrue(res["result"]["isError"])

        # Upstream socket drop during /users/me returns clean 502 JSON
        self.mm_state.drop_next_me_get = True
        st2, _, body2 = self._mcp({"jsonrpc": "2.0", "id": 11, "method": "ping"})
        self.assertEqual(st2, 502)
        self.assertIn("error", body2)

        # Unexpected handler exception returns sanitized 500 JSON (no traceback/detail leak)
        orig_get_me = self.mcp_server.mm_client.get_me

        def _boom(_token: str) -> dict[str, Any]:
            raise RuntimeError("sensitive-internal-detail")

        self.mcp_server.mm_client.get_me = _boom  # type: ignore[method-assign]
        try:
            st_err, _, body_err = self._mcp({"jsonrpc": "2.0", "id": 13, "method": "ping"})
            self.assertEqual(st_err, 500)
            self.assertEqual(body_err, {"error": "Internal server error"})
        finally:
            self.mcp_server.mm_client.get_me = orig_get_me  # type: ignore[method-assign]

        # Saturating concurrency semaphore returns 503 on POST /mcp while /healthz stays 200
        acquired = 0
        while self.mcp_server.in_flight_semaphore.acquire(blocking=False):
            acquired += 1
        try:
            st3, _, _ = self._mcp({"jsonrpc": "2.0", "id": 12, "method": "ping"})
            self.assertEqual(st3, 503)
            hz_status, _, _ = self._http("GET", "/healthz")
            self.assertEqual(hz_status, 200)
        finally:
            for _ in range(acquired):
                self.mcp_server.in_flight_semaphore.release()

    def test_config_validation_rejects_insecure_and_malformed_urls(self) -> None:
        with self.assertRaises(ValueError):
            Config.from_env({"MM_EXTERNAL_URL": "http://mattermost.example.com"})
        for bad_env in (
            {"MM_EXTERNAL_URL": 'https://mattermost.example.com/a"b'},
            {"MM_EXTERNAL_URL": "https://mattermost.example.com/\r\nx"},
            {"MM_EXTERNAL_URL": "https://mattermost.example.com", "MM_MCP_PATH": '/mcp"x'},
            {"MM_EXTERNAL_URL": "https://mattermost.example.com", "MM_MCP_PATH": "/mcp\\bad"},
            {"MM_EXTERNAL_URL": "https://mattermost.example.com", "MM_MCP_MAX_CONCURRENT_REQUESTS": "0"},
        ):
            with self.assertRaises(ValueError, msg=f"Expected ValueError for env={bad_env!r}"):
                Config.from_env(bad_env)
        cfg = Config.from_env(
            {
                "MM_EXTERNAL_URL": "https://mattermost.example.com/",
                "MM_INTERNAL_URL": "http://mattermost.mattermost.svc.cluster.local:8065/",
                "MM_MCP_READ_ONLY": "true",
            }
        )
        self.assertEqual(cfg.mm_external_url, "https://mattermost.example.com")
        self.assertEqual(cfg.mm_internal_url, "http://mattermost.mattermost.svc.cluster.local:8065")
        self.assertTrue(cfg.read_only)

    def test_client_rejects_non_v4_and_traversal_paths(self) -> None:
        client = MattermostClient(f"http://127.0.0.1:{self.mm_port}")
        for bad_path in (
            "/oauth/authorize",
            "/api/v4/users/username/..",
            "/api/v4/users/username/.",
            "/api/v4/users/username/%2e%2e",
            "/api/v4/users/me?admin=1",
            "/api/v4/users/me#frag",
            "/api/v4/users/me\n",
        ):
            with self.assertRaises(ValueError, msg=f"Expected ValueError for api_path={bad_path!r}"):
                client.request("GET", bad_path, token=VALID_TOKEN)

    def test_unexpected_upstream_json_shape_returns_tool_error(self) -> None:
        self.mm_state.malformed_post_next = True
        st, _, res = self._mcp(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "get_post", "arguments": {"post_id": POST_ID}},
            }
        )
        self.assertEqual(st, 200)
        self.assertTrue(res["result"]["isError"])
        self.assertIn("Unexpected Mattermost response shape", res["result"]["content"][0]["text"])

    def test_module_entrypoint_and_dockerfile_isolation(self) -> None:
        repo_root = pathlib.Path(__file__).resolve().parent.parent
        # Verify -s -B -P works with PYTHONPATH=src (exits 2 on missing MM_EXTERNAL_URL, not 1 ModuleNotFoundError)
        env = {"PYTHONPATH": str(repo_root / "src")}
        if os.name == "nt" and "SYSTEMROOT" in os.environ:
            env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        proc = subprocess.run(
            [sys.executable, "-s", "-B", "-P", "-m", "mattermost_mcp"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 2, f"Expected exit 2, got {proc.returncode}: {proc.stderr}")
        self.assertNotIn("No module named", proc.stderr)
        self.assertIn("MM_EXTERNAL_URL is required", proc.stderr)

        # Verify Dockerfile installs into purelib when using python -I isolated mode
        dockerfile = (repo_root / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn('ENTRYPOINT ["python", "-I", "-B", "-m", "mattermost_mcp"]', dockerfile)
        self.assertIn('sysconfig.get_path("purelib")', dockerfile)
        self.assertNotIn("PYTHONPATH=/app/src", dockerfile)

    def test_open_source_repo_uses_public_or_example_hosts_only(self) -> None:
        repo_root = pathlib.Path(__file__).resolve().parent.parent
        allowed_hosts = {
            "localhost",
            "127.0.0.1",
            "mattermost",
            "github.com",
            "docs.mattermost.com",
            "modelcontextprotocol.io",
            "datatracker.ietf.org",
            "www.apache.org",
            "mattermost.mattermost.svc.cluster.local",
        }
        url_re = re.compile(r"https?://[^\s'\"`<>)\]};]+")
        for path in repo_root.rglob("*"):
            if not path.is_file() or ".git" in path.parts or "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for match in url_re.findall(text):
                host = (urlparse(match).hostname or "").lower()
                if not host:
                    continue
                is_example = (
                    host == "example.com"
                    or host == "example.net"
                    or host.endswith(".example.com")
                    or host.endswith(".example.net")
                    or host.endswith(".svc.cluster.local")
                )
                self.assertTrue(
                    is_example or host in allowed_hosts,
                    f"Unexpected non-example host {host!r} in {path.relative_to(repo_root)}",
                )

        # Verify example Kubernetes NetworkPolicy scopes ingress to ingress-nginx controller pods
        k8s_manifest = (repo_root / "deploy" / "kubernetes" / "manifests.yaml").read_text(
            encoding="utf-8"
        )
        self.assertIn("app.kubernetes.io/component: controller", k8s_manifest)


if __name__ == "__main__":
    unittest.main()
