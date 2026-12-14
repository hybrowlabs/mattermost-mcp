# Setup Guide — `mattermost-mcp`

This guide walks through deploying `mattermost-mcp` with per-user OAuth 2.0 against a self-hosted Mattermost server (Team Edition or Enterprise) and connecting **Rakazo**, **Claude Code**, **Cursor**, and **VS Code**.

---

## Prerequisites

- Mattermost server (Team Edition or Enterprise, v10+ / v11+ / v12+) reachable over HTTPS (for example `https://mattermost.example.com`).
- Mattermost **System Admin** access to enable the OAuth 2.0 Service Provider and register one OAuth 2.0 Application.
- Docker, Docker Compose, or Kubernetes (with an HTTPS reverse proxy / Ingress controller).

---

## Step 1 — Enable OAuth 2.0 on Mattermost

1. In Mattermost, open **System Console > Integrations > Integration Management**.
2. Set **Enable OAuth 2.0 Service Provider** to **`true`** (`ServiceSettings.EnableOAuthServiceProvider = true`).
3. Verify **Site URL** is set under **System Console > Environment > Web Server** (for example `https://mattermost.example.com`).
4. Confirm RFC 8414 OAuth discovery is live:

   ```bash
   curl -fsS https://mattermost.example.com/.well-known/oauth-authorization-server | python3 -m json.tool
   ```

   You should see `issuer`, `authorization_endpoint`, `token_endpoint`, and `"code_challenge_methods_supported": ["S256"]`.

*(Optional)* If you also want to allow Personal Access Tokens for headless automation or CLI clients without OAuth, set **Enable Personal Access Tokens** to `true` in the same Integration Management page.

---

## Step 2 — Deploy `mattermost-mcp` Behind HTTPS

### Option A: Kubernetes (Recommended for Cluster Deployments)

1. Build and push the container image from this repository to your container registry:

   ```bash
   docker build -t registry.example.com/mattermost-mcp:0.1.0 .
   docker push registry.example.com/mattermost-mcp:0.1.0
   ```

2. Edit [`deploy/kubernetes/manifests.yaml`](../deploy/kubernetes/manifests.yaml):
   - Replace `mattermost.example.com` with your Mattermost hostname.
   - Set `MM_INTERNAL_URL` to your cluster-internal Mattermost Service (for example `http://mattermost.mattermost.svc.cluster.local:8065`).
   - Update `secretName` to your existing TLS secret (for example `mattermost-tls`).
   - Replace `registry.example.com/mattermost-mcp:0.1.0` with your pushed image (ideally pinned by `@sha256:...` digest).
3. Apply the manifests:

   ```bash
   kubectl apply -f deploy/kubernetes/manifests.yaml
   kubectl -n mattermost rollout status deploy/mattermost-mcp
   ```

Notice that the Ingress routes **only** three exact paths to `mattermost-mcp`:
- `/mcp`
- `/.well-known/oauth-protected-resource`
- `/.well-known/oauth-protected-resource/mcp`

Mattermost continues serving `/`, `/api/v4/...`, `/oauth/...`, and `/.well-known/oauth-authorization-server` unchanged.

### Option B: Docker Compose + Reverse Proxy (Nginx / Caddy)

1. Update `MM_EXTERNAL_URL` in [`docker-compose.yml`](../docker-compose.yml) and run:

   ```bash
   docker compose up -d --build
   ```

2. Proxy the three paths in Nginx on your Mattermost virtual host:

   ```nginx
   location = /mcp {
       proxy_pass http://127.0.0.1:8080/mcp;
       proxy_set_header Host $host;
       proxy_set_header X-Forwarded-Proto $scheme;
       client_max_body_size 256k;
   }

   location = /.well-known/oauth-protected-resource {
       proxy_pass http://127.0.0.1:8080/.well-known/oauth-protected-resource;
       proxy_set_header Host $host;
   }

   location = /.well-known/oauth-protected-resource/mcp {
       proxy_pass http://127.0.0.1:8080/.well-known/oauth-protected-resource/mcp;
       proxy_set_header Host $host;
   }
   ```

### Verify Deployment

```bash
# 1. Protected Resource Metadata (expect HTTP 200 JSON)
curl -fsS https://mattermost.example.com/.well-known/oauth-protected-resource/mcp

# 2. Unauthenticated MCP call (expect HTTP 401 + WWW-Authenticate header)
curl -i -X POST https://mattermost.example.com/mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize"}'
```

Confirm the `401` response includes:
```http
WWW-Authenticate: Bearer resource_metadata="https://mattermost.example.com/.well-known/oauth-protected-resource/mcp"
```

---

## Step 3 — Connect Rakazo (Per-User OAuth 2.0)

In **Rakazo**, every user should sign in with their **own** Mattermost account so each user's bots only see that user's teams, channels, and DMs.

> **Important:** Do **not** add Mattermost as an *Organization-owned* MCP server in Rakazo, because an organization-owned server shares one credential across all organization members. Instead, configure one deployment-wide **Default OAuth Client** so each user connects `https://mattermost.example.com/mcp` personally.

### 3.1 Register One OAuth 2.0 Application in Mattermost

1. In Mattermost, open **Product menu > Integrations > OAuth 2.0 Applications > Add OAuth 2.0 Application**.
2. Fill in:
   - **Is Trusted:** `No` (so every user sees the Mattermost consent screen before authorizing).
   - **Display Name:** `Assistant MCP` (or your assistant name).
   - **Description:** `Per-user MCP access for AI assistants`.
   - **Homepage:** `https://assistant.example.com` (your Rakazo origin).
   - **Callback URLs:** `https://assistant.example.com/mcp/oauth/callback`
3. Save and copy the generated **Client ID** and **Client Secret**.

### 3.2 Save as a Default OAuth Client in Rakazo (Admin, One Time)

In Rakazo admin settings (or via `MCP_OAUTH_DEFAULT_CLIENTS`), register the Mattermost issuer:

- **Issuer URL:** `https://mattermost.example.com`
- **Client ID:** `<your Mattermost OAuth Client ID>`
- **Client Secret:** `<your Mattermost OAuth Client Secret>`
- **Scope:** `user`
- **Allowed MCP Server Origins:** `https://mattermost.example.com` (or `https://mcp.example.com` if hosted separately)

### 3.3 Each User Connects Their Own Account

1. Any Rakazo user opens **Settings > Integrations > Add Custom MCP Server** (in their own account/Space — not shared with the organization).
2. Enters:
   - **Name:** `Mattermost`
   - **URL:** `https://mattermost.example.com/mcp`
   - **Transport:** `Streamable HTTP`
3. Clicks **Sign in**. Rakazo redirects to `https://mattermost.example.com/oauth/authorize` (with PKCE `S256`).
4. The user approves access in Mattermost and is redirected back to Rakazo.
5. Rakazo stores that user's encrypted OAuth token under their own `userId`. Ask any bot: *"Who am I on Mattermost and which teams am I in?"* to verify.

---

## Step 4 — Connect Other MCP Clients

### Claude Code

If Dynamic Client Registration (DCR) is disabled on Mattermost, use a Personal Access Token:

```bash
claude mcp add --transport http mattermost https://mattermost.example.com/mcp \
  --header "Authorization: Bearer $MM_TOKEN"
```

If DCR is enabled on Mattermost (`ServiceSettings.EnableOAuthDynamicClientRegistration = true`), omit `--header` and sign in interactively via `/mcp`.

### VS Code (`.vscode/mcp.json`)

```json
{
  "inputs": [
    {
      "type": "promptString",
      "id": "mattermost-token",
      "description": "Mattermost Personal Access Token",
      "password": true
    }
  ],
  "servers": {
    "mattermost": {
      "type": "http",
      "url": "https://mattermost.example.com/mcp",
      "headers": {
        "Authorization": "Bearer ${input:mattermost-token}"
      }
    }
  }
}
```

### Cursor

Add a remote Streamable HTTP MCP server pointing to `https://mattermost.example.com/mcp` with either OAuth or an `Authorization: Bearer <token>` header.

---

## Security Best Practices

1. **Always terminate TLS in front of `mattermost-mcp`** and keep `MM_MCP_ALLOW_INSECURE_HTTP=false`.
2. **Start read-only if desired:** Set `MM_MCP_READ_ONLY=true` to expose only the 13 read-only tools and hard-reject all write tool calls on the server.
3. **Require confirmation for write tools in your MCP client:** All 6 write tools advertise `readOnlyHint: false`. Keep per-call approval enabled for posting, DMs, and pinning.
4. **Disable proxy access logging on `/mcp`** (`nginx.ingress.kubernetes.io/enable-access-log: "false"`) and never log `Authorization` headers.
5. **Apply a default-deny `NetworkPolicy`** in Kubernetes so `mattermost-mcp` can talk only to `kube-dns` and your Mattermost Service port `8065`.

---

## Troubleshooting

- **`401 Unauthorized` loop during OAuth:** Verify `MM_EXTERNAL_URL` matches Mattermost's **Site URL** exactly (no trailing slash mismatch) and confirm the callback URL in the Mattermost OAuth app matches your client (`https://assistant.example.com/mcp/oauth/callback` for Rakazo).
- **Client says "Dynamic Client Registration unsupported":** Register a pre-registered OAuth 2.0 Application in Mattermost (Step 3.1) and add it to Rakazo's Default OAuth Clients (Step 3.2), or use a Personal Access Token.
- **`403 Forbidden` with `Origin not allowed`:** If a browser-based MCP client connects directly, add its origin to `MM_MCP_ALLOWED_ORIGINS`.
- **Write tools missing or rejected:** Check whether `MM_MCP_READ_ONLY` is set to `true`.
