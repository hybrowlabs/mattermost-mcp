# mattermost-mcp

An open-source, stateless, **per-user OAuth 2.0 Streamable-HTTP MCP server** for **Mattermost REST API v4** — built in pure Python standard library (zero third-party runtime dependencies) under the **Apache 2.0** license.

Connect **Rakazo**, **Claude Code**, **Cursor**, **VS Code**, or any remote MCP client to your self-hosted **Mattermost Team Edition** (v10 / v11 / v12+) or Enterprise instance without upgrading editions, paying per-seat Enterprise MCP licensing, or sharing a single admin/bot token across users.

---

## Why `mattermost-mcp`?

| Feature | `mattermost-mcp` | Official `mattermost-ai` HTTP MCP |
|---|---|---|
| Works on Mattermost Team Edition (v10/v11/v12+) | **Yes** | No (requires v12+ and Enterprise / Entry license) |
| Unlimited message history (no Entry 10k-post cap) | **Yes** | Requires paid Enterprise license |
| Per-user OAuth 2.0 sign-in (RFC 9728 + PKCE) | **Yes** | Yes |
| Personal Access Token / Bot token support | **Yes** | Yes |
| Zero stored credentials in MCP server | **Yes (stateless pass-through)** | Built into Mattermost |
| Zero third-party Python dependencies | **Yes (stdlib only)** | Go plugin binary |
| License | **Apache 2.0** | Commercial / Enterprise required for HTTP MCP |

---

## Architecture

```
┌───────────────────────────┐       HTTPS (Streamable HTTP + OAuth 2.0)
│  MCP Client               │ ────────────────────────────────────────────┐
│  (Rakazo, Claude Code,    │                                             ▼
│   Cursor, VS Code)        │       ┌───────────────────────────────────────────┐
│                           │       │  mattermost-mcp (stateless, no secrets)   │
│  Each user signs in via   │       │  • GET /.well-known/oauth-protected-      │
│  Mattermost OAuth 2.0     │       │        resource(/mcp)                     │
│  (PKCE S256)              │       │  • POST /mcp (JSON-RPC 2.0)               │
└─────────────┬─────────────┘       │  • Forwards ONLY caller's Bearer token    │
              │ OAuth consent       └─────────────────────┬─────────────────────┘
              ▼                                           │ REST API v4
┌─────────────────────────────────────────────────────────▼─────────────────────┐
│  Your Mattermost Server (https://mattermost.example.com)                      │
│  • Serves /.well-known/oauth-authorization-server, /oauth/authorize,          │
│    /oauth/access_token                                                        │
│  • Enforces each user's exact teams, channels, DMs, and roles on every call   │
└───────────────────────────────────────────────────────────────────────────────┘
```

- **Per-user isolation by design:** The gateway holds **zero** Mattermost tokens or admin keys. Every MCP request must carry the caller's own Mattermost OAuth access token (or PAT/bot token), validated directly against `/api/v4/users/me`. Missing or expired tokens receive `HTTP 401` with an RFC 9728 `WWW-Authenticate: Bearer resource_metadata="..."` header so MCP clients automatically run or refresh OAuth.
- **No silent credential leaks:** All HTTP redirects from Mattermost are refused (`3xx` fails closed), Mattermost IDs are strictly validated (`^[a-z0-9]{26}$`), request and response sizes are bounded, `Origin` headers are checked against an allowlist, and tokens are never logged.

---

## Quick Start

### 1. Run with Python (3.11+, zero dependencies)

```bash
git clone https://github.com/hybrowlabs/mattermost-mcp.git
cd mattermost-mcp
PYTHONPATH=src \
  MM_EXTERNAL_URL="https://mattermost.example.com" \
  MM_MCP_BIND="127.0.0.1" \
  MM_MCP_PORT="8080" \
  python -m mattermost_mcp
```

### 2. Run with Docker

```bash
docker build -t mattermost-mcp .
docker run --rm -p 127.0.0.1:8080:8080 \
  --read-only --cap-drop=ALL --security-opt=no-new-privileges \
  -e MM_EXTERNAL_URL="https://mattermost.example.com" \
  -e MM_MCP_BIND="0.0.0.0" \
  mattermost-mcp
```

Or deploy on Kubernetes using [`deploy/kubernetes/manifests.yaml`](deploy/kubernetes/manifests.yaml).

### 3. Configure Mattermost OAuth & Connect Clients

See the complete step-by-step **[Setup Guide](docs/setup-guide.md)** covering:
- Enabling OAuth 2.0 Service Provider on Mattermost and registering an OAuth 2.0 App
- Putting `mattermost-mcp` behind Nginx / Kubernetes Ingress alongside Mattermost
- Connecting **Rakazo** (per-user OAuth via Default OAuth Clients)
- Connecting **Claude Code**, **Cursor**, and **VS Code**
- Optional **Personal Access Token** / **Bot token** usage and read-only mode

---

## Configuration (Environment Variables)

| Variable | Required | Default | Description |
|---|---|---|---|
| `MM_EXTERNAL_URL` | **Yes** | — | Public HTTPS URL of your Mattermost server (e.g. `https://mattermost.example.com`). Advertised as the OAuth 2.0 authorization server in RFC 9728 metadata. |
| `MM_INTERNAL_URL` | No | `MM_EXTERNAL_URL` | Optional internal URL for API calls (e.g. `http://mattermost.mattermost.svc.cluster.local:8065`). Avoids hairpinning while keeping external OAuth URLs public. |
| `MM_MCP_PUBLIC_URL` | No | `MM_EXTERNAL_URL` | Public HTTPS origin where `mattermost-mcp` itself is exposed (set this if hosted on a separate domain like `https://mcp.example.com`). |
| `MM_MCP_PATH` | No | `/mcp` | HTTP path serving the MCP Streamable HTTP endpoint. |
| `MM_MCP_BIND` | No | `127.0.0.1` | Bind address (`0.0.0.0` inside containers). |
| `MM_MCP_PORT` | No | `8080` | Listening TCP port. |
| `MM_MCP_READ_ONLY` | No | `false` | Set `true` to hide and block all state-changing tools (exposes only the 13 read-only tools). |
| `MM_MCP_TRACK_AI_GENERATED` | No | `true` | Adds `props.ai_generated_by` with the calling user's ID to posts created via MCP. |
| `MM_MCP_ALLOWED_ORIGINS` | No | *(external + public origins)* | Comma-separated extra browser origins allowed if browser clients send an `Origin` header. |
| `MM_MCP_OAUTH_SCOPES` | No | `user` | Space-separated OAuth scopes advertised in RFC 9728 metadata. |
| `MM_MCP_TIMEOUT_SECONDS` | No | `20` | Upstream Mattermost HTTP request timeout (`1`–`120`). |
| `MM_MCP_MAX_REQUEST_BYTES` | No | `262144` | Max inbound JSON-RPC request body size (256 KiB). |
| `MM_MCP_MAX_RESPONSE_BYTES` | No | `4194304` | Max upstream Mattermost response size (4 MiB). |
| `MM_MCP_ALLOW_INSECURE_HTTP` | No | `false` | Local development only: allow `http://` for `MM_EXTERNAL_URL` / `MM_MCP_PUBLIC_URL`. |

---

## Tool Catalog (19 Curated Tools)

Every tool carries MCP annotations (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) so clients can prompt users before state-changing actions.

### Read-Only Tools (13)

| Tool | Description |
|---|---|
| `get_me` | Get the signed-in Mattermost user's profile |
| `list_teams` | List teams the signed-in user belongs to |
| `list_channels` | List channels visible to the user (optional `team_id` and type filters `O`/`P`/`D`/`G`) |
| `get_channel` | Fetch a channel by `channel_id` or `team_id` + `channel_name` |
| `read_channel_posts` | Read paginated posts in a channel (`page`, `per_page`, `since`, `before`, `after`) |
| `read_thread` | Read a post and all replies in its thread |
| `get_post` | Fetch a single post by ID |
| `search_posts` | Search visible posts using Mattermost search modifiers (`in:`, `from:`, `before:`, `after:`) |
| `list_pinned_posts` | List pinned posts in a channel |
| `list_saved_posts` | List the signed-in user's saved (flagged) posts |
| `get_user` | Look up a user by `user_id` or `username` |
| `search_users` | Search users by name, username, nickname, or email |
| `list_channel_members` | List members of a channel |

### State-Changing Tools (6 — disabled when `MM_MCP_READ_ONLY=true`)

| Tool | Description |
|---|---|
| `create_post` | Post a message in a channel (or reply via `root_id`) as the signed-in user |
| `reply_to_thread` | Reply to any post in a thread (resolves the thread's true root automatically) |
| `send_dm` | Send a direct message to a user by `username` or `user_id` |
| `add_reaction` | Add an emoji reaction to a post |
| `pin_post` | Pin a post to its channel |
| `save_post` | Save (flag) a post for the signed-in user |

---

## Development & Tests

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
```

---

## License

Apache License 2.0 — see [LICENSE](LICENSE).
