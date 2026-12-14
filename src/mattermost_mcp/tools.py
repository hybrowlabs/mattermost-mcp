"""Curated Mattermost REST API v4 MCP tool definitions and handlers."""

from __future__ import annotations

import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Callable

from .client import (
    MattermostClient,
    MattermostError,
    validate_channel_name,
    validate_emoji_name,
    validate_mm_id,
    validate_username,
)
from .config import Config

MAX_MESSAGE_CHARS = 16_383


def _expect_dict(data: Any, context: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise MattermostError(f"Unexpected Mattermost response shape for {context}", status_code=502)
    return data


def _clamp_int(value: Any, *, default: int, minimum: int, maximum: int, name: str) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    return max(minimum, min(maximum, value))


def _require_str(args: dict[str, Any], name: str, *, max_len: int = 4000) -> str:
    val = args.get(name)
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{name} must be a non-empty string")
    if len(val) > max_len:
        raise ValueError(f"{name} exceeds maximum length of {max_len} characters")
    return val


def _project_user(user: dict[str, Any]) -> dict[str, Any]:
    """Return safe, non-sensitive Mattermost user fields."""
    return {
        "id": user.get("id", ""),
        "username": user.get("username", ""),
        "first_name": user.get("first_name", ""),
        "last_name": user.get("last_name", ""),
        "nickname": user.get("nickname", ""),
        "email": user.get("email", ""),
        "position": user.get("position", ""),
        "roles": user.get("roles", ""),
        "is_bot": bool(user.get("is_bot", False)),
    }


def _project_team(team: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": team.get("id", ""),
        "name": team.get("name", ""),
        "display_name": team.get("display_name", ""),
        "description": team.get("description", ""),
        "type": team.get("type", ""),
    }


def _project_channel(channel: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": channel.get("id", ""),
        "team_id": channel.get("team_id", ""),
        "name": channel.get("name", ""),
        "display_name": channel.get("display_name", ""),
        "type": channel.get("type", ""),
        "header": channel.get("header", ""),
        "purpose": channel.get("purpose", ""),
        "last_post_at": channel.get("last_post_at", 0),
        "total_msg_count": channel.get("total_msg_count", 0),
    }


def _project_post(post: dict[str, Any]) -> dict[str, Any]:
    props = post.get("props")
    ai_generated_by = props.get("ai_generated_by") if isinstance(props, dict) else None
    result: dict[str, Any] = {
        "id": post.get("id", ""),
        "channel_id": post.get("channel_id", ""),
        "user_id": post.get("user_id", ""),
        "root_id": post.get("root_id", ""),
        "create_at": post.get("create_at", 0),
        "update_at": post.get("update_at", 0),
        "message": post.get("message", ""),
        "type": post.get("type", ""),
        "is_pinned": bool(post.get("is_pinned", False)),
        "reply_count": post.get("reply_count", 0),
    }
    if post.get("file_ids"):
        result["file_ids"] = list(post["file_ids"])
    if ai_generated_by:
        result["ai_generated_by"] = ai_generated_by
    return result


def _project_post_list(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {"posts": [], "order": [], "count": 0}
    order = payload.get("order") or []
    posts_map = payload.get("posts") or {}
    ordered_posts = [
        _project_post(posts_map[pid]) for pid in order if isinstance(posts_map.get(pid), dict)
    ]
    return {
        "posts": ordered_posts,
        "count": len(ordered_posts),
        "next_post_id": payload.get("next_post_id", ""),
        "prev_post_id": payload.get("prev_post_id", ""),
    }


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    read_only: bool
    handler: Callable[[MattermostClient, Config, str, dict[str, Any], dict[str, Any]], Any]

    def to_mcp_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
            "annotations": {
                "readOnlyHint": self.read_only,
                "destructiveHint": False,
                "idempotentHint": self.read_only,
                "openWorldHint": False,
            },
        }


# --- Read-only tool handlers ---


def _handle_get_me(
    client: MattermostClient, cfg: Config, token: str, me: dict[str, Any], args: dict[str, Any]
) -> dict[str, Any]:
    return _project_user(me)


def _handle_list_teams(
    client: MattermostClient, cfg: Config, token: str, me: dict[str, Any], args: dict[str, Any]
) -> dict[str, Any]:
    data = client.request("GET", "/api/v4/users/me/teams", token=token)
    teams = [_project_team(t) for t in (data if isinstance(data, list) else []) if isinstance(t, dict)]
    return {"teams": teams, "count": len(teams)}


def _handle_list_channels(
    client: MattermostClient, cfg: Config, token: str, me: dict[str, Any], args: dict[str, Any]
) -> dict[str, Any]:
    team_id = args.get("team_id")
    include_deleted = bool(args.get("include_deleted", False))
    if team_id:
        tid = validate_mm_id(team_id, "team_id")
        path = f"/api/v4/users/me/teams/{tid}/channels"
    else:
        path = "/api/v4/users/me/channels"
    query: dict[str, Any] = {}
    if include_deleted:
        query["include_deleted"] = "true"
    data = client.request("GET", path, token=token, query=query)
    raw_channels = [c for c in (data if isinstance(data, list) else []) if isinstance(c, dict)]
    channel_types = args.get("types")
    if isinstance(channel_types, list) and channel_types:
        allowed = {str(t).upper() for t in channel_types}
        raw_channels = [c for c in raw_channels if str(c.get("type", "")).upper() in allowed]
    limit = _clamp_int(args.get("limit"), default=50, minimum=1, maximum=200, name="limit")
    projected = [_project_channel(c) for c in raw_channels[:limit]]
    return {"channels": projected, "count": len(projected), "total_available": len(raw_channels)}


def _handle_get_channel(
    client: MattermostClient, cfg: Config, token: str, me: dict[str, Any], args: dict[str, Any]
) -> dict[str, Any]:
    channel_id = args.get("channel_id")
    if channel_id:
        cid = validate_mm_id(channel_id, "channel_id")
        data = _expect_dict(client.request("GET", f"/api/v4/channels/{cid}", token=token), "channel")
        return _project_channel(data)
    team_id = validate_mm_id(args.get("team_id"), "team_id")
    channel_name = validate_channel_name(args.get("channel_name"))
    encoded_name = urllib.parse.quote(channel_name, safe="")
    data = _expect_dict(
        client.request("GET", f"/api/v4/teams/{team_id}/channels/name/{encoded_name}", token=token),
        "channel",
    )
    return _project_channel(data)


def _handle_read_channel_posts(
    client: MattermostClient, cfg: Config, token: str, me: dict[str, Any], args: dict[str, Any]
) -> dict[str, Any]:
    cid = validate_mm_id(args.get("channel_id"), "channel_id")
    page = _clamp_int(args.get("page"), default=0, minimum=0, maximum=1000, name="page")
    per_page = _clamp_int(args.get("per_page"), default=30, minimum=1, maximum=100, name="per_page")
    query: dict[str, Any] = {"page": page, "per_page": per_page}
    if args.get("since") is not None:
        query["since"] = _clamp_int(args["since"], default=0, minimum=0, maximum=10**15, name="since")
    if args.get("before"):
        query["before"] = validate_mm_id(args["before"], "before")
    if args.get("after"):
        query["after"] = validate_mm_id(args["after"], "after")
    data = client.request("GET", f"/api/v4/channels/{cid}/posts", token=token, query=query)
    return _project_post_list(data)


def _handle_read_thread(
    client: MattermostClient, cfg: Config, token: str, me: dict[str, Any], args: dict[str, Any]
) -> dict[str, Any]:
    pid = validate_mm_id(args.get("post_id"), "post_id")
    per_page = _clamp_int(args.get("per_page"), default=50, minimum=1, maximum=100, name="per_page")
    data = client.request("GET", f"/api/v4/posts/{pid}/thread", token=token, query={"perPage": per_page})
    return _project_post_list(data)


def _handle_get_post(
    client: MattermostClient, cfg: Config, token: str, me: dict[str, Any], args: dict[str, Any]
) -> dict[str, Any]:
    pid = validate_mm_id(args.get("post_id"), "post_id")
    data = _expect_dict(client.request("GET", f"/api/v4/posts/{pid}", token=token), "post")
    return _project_post(data)


def _handle_search_posts(
    client: MattermostClient, cfg: Config, token: str, me: dict[str, Any], args: dict[str, Any]
) -> dict[str, Any]:
    terms = _require_str(args, "terms", max_len=2000).strip()
    is_or_search = bool(args.get("is_or_search", False))
    body: dict[str, Any] = {"terms": terms, "is_or_search": is_or_search}
    if args.get("page") is not None:
        body["page"] = _clamp_int(args["page"], default=0, minimum=0, maximum=100, name="page")
    if args.get("per_page") is not None:
        body["per_page"] = _clamp_int(
            args["per_page"], default=20, minimum=1, maximum=100, name="per_page"
        )
    team_id = args.get("team_id")
    if team_id:
        tid = validate_mm_id(team_id, "team_id")
        path = f"/api/v4/teams/{tid}/posts/search"
    else:
        path = "/api/v4/posts/search"
    data = client.request("POST", path, token=token, json_body=body)
    return _project_post_list(data)


def _handle_list_pinned_posts(
    client: MattermostClient, cfg: Config, token: str, me: dict[str, Any], args: dict[str, Any]
) -> dict[str, Any]:
    cid = validate_mm_id(args.get("channel_id"), "channel_id")
    data = client.request("GET", f"/api/v4/channels/{cid}/pinned", token=token)
    return _project_post_list(data)


def _handle_list_saved_posts(
    client: MattermostClient, cfg: Config, token: str, me: dict[str, Any], args: dict[str, Any]
) -> dict[str, Any]:
    me_id = validate_mm_id(me.get("id"), "me.id")
    page = _clamp_int(args.get("page"), default=0, minimum=0, maximum=100, name="page")
    per_page = _clamp_int(args.get("per_page"), default=30, minimum=1, maximum=100, name="per_page")
    query: dict[str, Any] = {"page": page, "per_page": per_page}
    if args.get("channel_id"):
        query["channel_id"] = validate_mm_id(args["channel_id"], "channel_id")
    if args.get("team_id"):
        query["team_id"] = validate_mm_id(args["team_id"], "team_id")
    data = client.request("GET", f"/api/v4/users/{me_id}/posts/flagged", token=token, query=query)
    return _project_post_list(data)


def _handle_get_user(
    client: MattermostClient, cfg: Config, token: str, me: dict[str, Any], args: dict[str, Any]
) -> dict[str, Any]:
    if args.get("user_id"):
        uid = validate_mm_id(args["user_id"], "user_id")
        data = _expect_dict(client.request("GET", f"/api/v4/users/{uid}", token=token), "user")
        return _project_user(data)
    username = validate_username(args.get("username"))
    encoded = urllib.parse.quote(username, safe="")
    data = _expect_dict(client.request("GET", f"/api/v4/users/username/{encoded}", token=token), "user")
    return _project_user(data)


def _handle_search_users(
    client: MattermostClient, cfg: Config, token: str, me: dict[str, Any], args: dict[str, Any]
) -> dict[str, Any]:
    term = _require_str(args, "term", max_len=256).strip()
    limit = _clamp_int(args.get("limit"), default=25, minimum=1, maximum=100, name="limit")
    body: dict[str, Any] = {"term": term, "limit": limit}
    if args.get("team_id"):
        body["team_id"] = validate_mm_id(args["team_id"], "team_id")
    if args.get("in_channel_id"):
        body["in_channel_id"] = validate_mm_id(args["in_channel_id"], "in_channel_id")
    data = client.request("POST", "/api/v4/users/search", token=token, json_body=body)
    users = [_project_user(u) for u in (data if isinstance(data, list) else []) if isinstance(u, dict)]
    return {"users": users, "count": len(users)}


def _handle_list_channel_members(
    client: MattermostClient, cfg: Config, token: str, me: dict[str, Any], args: dict[str, Any]
) -> dict[str, Any]:
    cid = validate_mm_id(args.get("channel_id"), "channel_id")
    page = _clamp_int(args.get("page"), default=0, minimum=0, maximum=100, name="page")
    per_page = _clamp_int(args.get("per_page"), default=50, minimum=1, maximum=100, name="per_page")
    members = client.request(
        "GET", f"/api/v4/channels/{cid}/members", token=token, query={"page": page, "per_page": per_page}
    )
    projected = [
        {
            "user_id": m.get("user_id", ""),
            "channel_id": m.get("channel_id", ""),
            "roles": m.get("roles", ""),
            "scheme_admin": bool(m.get("scheme_admin", False)),
        }
        for m in (members if isinstance(members, list) else [])
        if isinstance(m, dict)
    ]
    return {"members": projected, "count": len(projected)}


# --- State-changing tool handlers ---


def _post_payload(
    *,
    channel_id: str,
    message: str,
    cfg: Config,
    me: dict[str, Any],
    root_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"channel_id": channel_id, "message": message}
    if root_id:
        payload["root_id"] = root_id
    if cfg.track_ai_generated and me.get("id"):
        payload["props"] = {"ai_generated_by": str(me["id"])}
    return payload


def _handle_create_post(
    client: MattermostClient, cfg: Config, token: str, me: dict[str, Any], args: dict[str, Any]
) -> dict[str, Any]:
    cid = validate_mm_id(args.get("channel_id"), "channel_id")
    message = _require_str(args, "message", max_len=MAX_MESSAGE_CHARS)
    root_id = validate_mm_id(args["root_id"], "root_id") if args.get("root_id") else None
    body = _post_payload(channel_id=cid, message=message, cfg=cfg, me=me, root_id=root_id)
    data = _expect_dict(client.request("POST", "/api/v4/posts", token=token, json_body=body), "post")
    return _project_post(data)


def _handle_reply_to_thread(
    client: MattermostClient, cfg: Config, token: str, me: dict[str, Any], args: dict[str, Any]
) -> dict[str, Any]:
    pid = validate_mm_id(args.get("post_id"), "post_id")
    message = _require_str(args, "message", max_len=MAX_MESSAGE_CHARS)
    parent = _expect_dict(client.request("GET", f"/api/v4/posts/{pid}", token=token), "parent post")
    channel_id = validate_mm_id(parent.get("channel_id"), "parent.channel_id")
    root_id = parent.get("root_id") or parent.get("id")
    root_id = validate_mm_id(root_id, "root_id")
    body = _post_payload(channel_id=channel_id, message=message, cfg=cfg, me=me, root_id=root_id)
    data = _expect_dict(client.request("POST", "/api/v4/posts", token=token, json_body=body), "post")
    return _project_post(data)


def _handle_send_dm(
    client: MattermostClient, cfg: Config, token: str, me: dict[str, Any], args: dict[str, Any]
) -> dict[str, Any]:
    me_id = validate_mm_id(me.get("id"), "me.id")
    message = _require_str(args, "message", max_len=MAX_MESSAGE_CHARS)
    if args.get("user_id"):
        target_id = validate_mm_id(args["user_id"], "user_id")
    else:
        username = validate_username(args.get("username"))
        encoded = urllib.parse.quote(username, safe="")
        target = _expect_dict(client.request("GET", f"/api/v4/users/username/{encoded}", token=token), "user")
        target_id = validate_mm_id(target.get("id"), "target.id")
    dm_channel = _expect_dict(
        client.request("POST", "/api/v4/channels/direct", token=token, json_body=[me_id, target_id]),
        "direct channel",
    )
    cid = validate_mm_id(dm_channel.get("id"), "dm_channel.id")
    body = _post_payload(channel_id=cid, message=message, cfg=cfg, me=me)
    data = _expect_dict(client.request("POST", "/api/v4/posts", token=token, json_body=body), "post")
    return _project_post(data)


def _handle_add_reaction(
    client: MattermostClient, cfg: Config, token: str, me: dict[str, Any], args: dict[str, Any]
) -> dict[str, Any]:
    me_id = validate_mm_id(me.get("id"), "me.id")
    pid = validate_mm_id(args.get("post_id"), "post_id")
    emoji_name = validate_emoji_name(args.get("emoji_name"))
    data = _expect_dict(
        client.request(
            "POST",
            "/api/v4/reactions",
            token=token,
            json_body={"user_id": me_id, "post_id": pid, "emoji_name": emoji_name},
        ),
        "reaction",
    )
    return {
        "user_id": data.get("user_id", me_id),
        "post_id": data.get("post_id", pid),
        "emoji_name": data.get("emoji_name", emoji_name),
        "create_at": data.get("create_at", 0),
    }


def _handle_pin_post(
    client: MattermostClient, cfg: Config, token: str, me: dict[str, Any], args: dict[str, Any]
) -> dict[str, Any]:
    pid = validate_mm_id(args.get("post_id"), "post_id")
    client.request("POST", f"/api/v4/posts/{pid}/pin", token=token)
    return {"post_id": pid, "pinned": True}


def _handle_save_post(
    client: MattermostClient, cfg: Config, token: str, me: dict[str, Any], args: dict[str, Any]
) -> dict[str, Any]:
    me_id = validate_mm_id(me.get("id"), "me.id")
    pid = validate_mm_id(args.get("post_id"), "post_id")
    client.request(
        "PUT",
        f"/api/v4/users/{me_id}/preferences",
        token=token,
        json_body=[{"user_id": me_id, "category": "flagged_post", "name": pid, "value": "true"}],
    )
    return {"post_id": pid, "saved": True, "saved_at_ms": int(time.time() * 1000)}


ALL_TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="get_me",
        description="Get the currently authenticated Mattermost user's profile.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        read_only=True,
        handler=_handle_get_me,
    ),
    ToolSpec(
        name="list_teams",
        description="List Mattermost teams that the signed-in user belongs to.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        read_only=True,
        handler=_handle_list_teams,
    ),
    ToolSpec(
        name="list_channels",
        description="List Mattermost channels visible to the signed-in user, optionally filtered by team_id or channel types (O=public, P=private, D=DM, G=group).",
        input_schema={
            "type": "object",
            "properties": {
                "team_id": {"type": "string", "description": "Optional 26-char Mattermost team ID."},
                "types": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["O", "P", "D", "G"]},
                    "description": "Optional channel types to include.",
                },
                "include_deleted": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
            "additionalProperties": False,
        },
        read_only=True,
        handler=_handle_list_channels,
    ),
    ToolSpec(
        name="get_channel",
        description="Get details for a Mattermost channel by channel_id, or by team_id + channel_name.",
        input_schema={
            "type": "object",
            "properties": {
                "channel_id": {"type": "string", "description": "26-char Mattermost channel ID."},
                "team_id": {"type": "string", "description": "26-char team ID (used with channel_name)."},
                "channel_name": {"type": "string", "description": "URL slug of the channel (used with team_id)."},
            },
            "additionalProperties": False,
        },
        read_only=True,
        handler=_handle_get_channel,
    ),
    ToolSpec(
        name="read_channel_posts",
        description="Read recent posts in a Mattermost channel.",
        input_schema={
            "type": "object",
            "properties": {
                "channel_id": {"type": "string", "description": "26-char Mattermost channel ID."},
                "page": {"type": "integer", "minimum": 0, "default": 0},
                "per_page": {"type": "integer", "minimum": 1, "maximum": 100, "default": 30},
                "since": {"type": "integer", "description": "Optional Unix timestamp in milliseconds."},
                "before": {"type": "string", "description": "Optional 26-char post ID to paginate before."},
                "after": {"type": "string", "description": "Optional 26-char post ID to paginate after."},
            },
            "required": ["channel_id"],
            "additionalProperties": False,
        },
        read_only=True,
        handler=_handle_read_channel_posts,
    ),
    ToolSpec(
        name="read_thread",
        description="Read a post and all replies in its Mattermost thread.",
        input_schema={
            "type": "object",
            "properties": {
                "post_id": {"type": "string", "description": "26-char ID of any post in the thread."},
                "per_page": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
            "required": ["post_id"],
            "additionalProperties": False,
        },
        read_only=True,
        handler=_handle_read_thread,
    ),
    ToolSpec(
        name="get_post",
        description="Get a single Mattermost post by ID.",
        input_schema={
            "type": "object",
            "properties": {
                "post_id": {"type": "string", "description": "26-char Mattermost post ID."},
            },
            "required": ["post_id"],
            "additionalProperties": False,
        },
        read_only=True,
        handler=_handle_get_post,
    ),
    ToolSpec(
        name="search_posts",
        description="Search Mattermost posts visible to the signed-in user (supports Mattermost search modifiers like in:channel, from:user, before:YYYY-MM-DD, after:YYYY-MM-DD).",
        input_schema={
            "type": "object",
            "properties": {
                "terms": {"type": "string", "description": "Search query terms."},
                "team_id": {"type": "string", "description": "Optional 26-char team ID to scope the search."},
                "is_or_search": {"type": "boolean", "default": False},
                "page": {"type": "integer", "minimum": 0, "default": 0},
                "per_page": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
            "required": ["terms"],
            "additionalProperties": False,
        },
        read_only=True,
        handler=_handle_search_posts,
    ),
    ToolSpec(
        name="list_pinned_posts",
        description="List pinned posts in a Mattermost channel.",
        input_schema={
            "type": "object",
            "properties": {
                "channel_id": {"type": "string", "description": "26-char Mattermost channel ID."},
            },
            "required": ["channel_id"],
            "additionalProperties": False,
        },
        read_only=True,
        handler=_handle_list_pinned_posts,
    ),
    ToolSpec(
        name="list_saved_posts",
        description="List posts saved (flagged) by the signed-in user.",
        input_schema={
            "type": "object",
            "properties": {
                "team_id": {"type": "string", "description": "Optional 26-char team ID."},
                "channel_id": {"type": "string", "description": "Optional 26-char channel ID."},
                "page": {"type": "integer", "minimum": 0, "default": 0},
                "per_page": {"type": "integer", "minimum": 1, "maximum": 100, "default": 30},
            },
            "additionalProperties": False,
        },
        read_only=True,
        handler=_handle_list_saved_posts,
    ),
    ToolSpec(
        name="get_user",
        description="Look up a Mattermost user by user_id or username.",
        input_schema={
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "26-char Mattermost user ID."},
                "username": {"type": "string", "description": "Mattermost username (with or without leading @)."},
            },
            "additionalProperties": False,
        },
        read_only=True,
        handler=_handle_get_user,
    ),
    ToolSpec(
        name="search_users",
        description="Search Mattermost users by name, username, nickname, or email.",
        input_schema={
            "type": "object",
            "properties": {
                "term": {"type": "string", "description": "Search term."},
                "team_id": {"type": "string", "description": "Optional 26-char team ID filter."},
                "in_channel_id": {"type": "string", "description": "Optional 26-char channel ID filter."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 25},
            },
            "required": ["term"],
            "additionalProperties": False,
        },
        read_only=True,
        handler=_handle_search_users,
    ),
    ToolSpec(
        name="list_channel_members",
        description="List members of a Mattermost channel.",
        input_schema={
            "type": "object",
            "properties": {
                "channel_id": {"type": "string", "description": "26-char Mattermost channel ID."},
                "page": {"type": "integer", "minimum": 0, "default": 0},
                "per_page": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
            "required": ["channel_id"],
            "additionalProperties": False,
        },
        read_only=True,
        handler=_handle_list_channel_members,
    ),
    # --- State-changing tools ---
    ToolSpec(
        name="create_post",
        description="Post a new message to a Mattermost channel (or reply if root_id is given) as the signed-in user.",
        input_schema={
            "type": "object",
            "properties": {
                "channel_id": {"type": "string", "description": "26-char Mattermost channel ID."},
                "message": {"type": "string", "description": "Markdown message body."},
                "root_id": {"type": "string", "description": "Optional 26-char root post ID for threading."},
            },
            "required": ["channel_id", "message"],
            "additionalProperties": False,
        },
        read_only=False,
        handler=_handle_create_post,
    ),
    ToolSpec(
        name="reply_to_thread",
        description="Reply to an existing Mattermost post/thread as the signed-in user.",
        input_schema={
            "type": "object",
            "properties": {
                "post_id": {"type": "string", "description": "26-char ID of the post or thread root to reply to."},
                "message": {"type": "string", "description": "Markdown reply message."},
            },
            "required": ["post_id", "message"],
            "additionalProperties": False,
        },
        read_only=False,
        handler=_handle_reply_to_thread,
    ),
    ToolSpec(
        name="send_dm",
        description="Send a direct message to a Mattermost user (by username or user_id) as the signed-in user.",
        input_schema={
            "type": "object",
            "properties": {
                "username": {"type": "string", "description": "Recipient Mattermost username."},
                "user_id": {"type": "string", "description": "Recipient 26-char Mattermost user ID."},
                "message": {"type": "string", "description": "Markdown direct message."},
            },
            "required": ["message"],
            "additionalProperties": False,
        },
        read_only=False,
        handler=_handle_send_dm,
    ),
    ToolSpec(
        name="add_reaction",
        description="Add an emoji reaction to a Mattermost post as the signed-in user.",
        input_schema={
            "type": "object",
            "properties": {
                "post_id": {"type": "string", "description": "26-char Mattermost post ID."},
                "emoji_name": {"type": "string", "description": "Emoji name without colons (e.g. thumbsup, white_check_mark)."},
            },
            "required": ["post_id", "emoji_name"],
            "additionalProperties": False,
        },
        read_only=False,
        handler=_handle_add_reaction,
    ),
    ToolSpec(
        name="pin_post",
        description="Pin a post to its Mattermost channel as the signed-in user.",
        input_schema={
            "type": "object",
            "properties": {
                "post_id": {"type": "string", "description": "26-char Mattermost post ID."},
            },
            "required": ["post_id"],
            "additionalProperties": False,
        },
        read_only=False,
        handler=_handle_pin_post,
    ),
    ToolSpec(
        name="save_post",
        description="Save (flag) a Mattermost post for the signed-in user.",
        input_schema={
            "type": "object",
            "properties": {
                "post_id": {"type": "string", "description": "26-char Mattermost post ID."},
            },
            "required": ["post_id"],
            "additionalProperties": False,
        },
        read_only=False,
        handler=_handle_save_post,
    ),
)


def enabled_tools(config: Config) -> dict[str, ToolSpec]:
    """Return active tools respecting MM_MCP_READ_ONLY."""
    return {
        spec.name: spec
        for spec in ALL_TOOLS
        if not (config.read_only and not spec.read_only)
    }
