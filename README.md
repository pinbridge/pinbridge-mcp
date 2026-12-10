# PinBridge MCP

[![pinbridge MCP connector – tool definition quality and endpoint health on Glama](https://glama.ai/mcp/connectors/io.pinbridge/pinbridge/badges/score.svg)](https://glama.ai/mcp/connectors/io.pinbridge/pinbridge)

`pinbridge-mcp` is the MCP server behind `https://mcp.pinbridge.io`. It lets an AI assistant (Claude, Cursor, any MCP client) publish, schedule, edit and measure Pinterest pins through the [PinBridge API](https://api.pinbridge.io/docs).

**Using it, not running it?** Start with the website:

- [Connect PinBridge to your AI assistant](https://www.pinbridge.io/docs/mcp/setup/) — API key or OAuth, client config, first pin
- [MCP documentation](https://www.pinbridge.io/docs/mcp/) and [usage policy](https://www.pinbridge.io/docs/mcp/usage-policy/)
- [Product page](https://www.pinbridge.io/mcp/)

This README covers the server itself: tools, auth, configuration and self-hosting.

## What it provides

- streamable HTTP transport (stateless, JSON responses) for remote hosting, `stdio` for local use
- two ways to authenticate: a PinBridge API key as a bearer token, or the OAuth 2.1 flow (with dynamic client registration) so clients such as Claude connect without a pasted key
- the full publishing loop: upload → dry run → publish → measure → edit / delete / retry
- MCP annotations on every tool, resources for accounts and boards, and a `publish_pin` prompt

The server is workspace-scoped: the API key (or the key minted by OAuth) resolves to one workspace and one project. Connecting or disconnecting a Pinterest account is deliberately not exposed: connecting needs a person to approve Pinterest's OAuth grant in a browser, and disconnecting drops every pending schedule on the account. Both live in the [dashboard](https://app.pinbridge.io), and the server instructions tell agents so. When nothing is connected, `list_pinterest_accounts` returns a `connect_url` (the dashboard's connect step) and a `next_step` telling the agent to share it. An organization can have several workspaces, so the links the server builds carry `?workspace=<id>` and open the key's own workspace. The server reads that id once per key from `GET /v1/workspaces`; when the API doesn't list workspaces for the key, the links stay as they were. `get_billing_status` returns the organization's shared figures and, with several workspaces, `by_workspace`. A connection approved for "All workspaces" holds an organization key: accounts, pins and schedules come from every workspace with their `workspace_id`, calls that name one of them run in its workspace, and `upload_asset` and the webhook tools take an optional `workspace_id` (sent as the `PinBridge-Workspace` header). `list_workspaces` lists them, and a `workspace_required` error tells the agent to pass one.

## Tools

Read tools (always registered):

| Area | Tools |
|---|---|
| Server | `server_info` |
| Accounts and boards | `list_pinterest_accounts`, `list_boards`, `check_board_access`, `list_related_terms` |
| Pins | `list_pins` (search `q`, `sort`, filters: account, board, status, error code, `removed`, since/until; slim summaries by default, `detail="full"` for every field; returns `items`, `total`, `has_more`), `get_pin`, `get_pin_analytics` (`source`: auto, stored or live; `include_daily=false` for totals only) |
| Schedules | `list_schedules` (same search, sort and filters; `sort=run_at_asc` puts the next run first), `get_schedule` |
| Reporting | `get_dashboard_summary` (pin outcomes, success rate, previous-period comparison, hourly or daily series, queue and upcoming schedules for any range up to 366 days) |
| Workspace | `list_workspaces` (the workspaces the connection reaches), `get_account_analytics` (same `source` and `include_daily`), `list_activity_logs`, `list_webhooks`, `get_billing_status`, `get_rate_meter` |

Write tools (registered when `PINBRIDGE_MCP_ENABLE_WRITE_TOOLS=true`):

| Area | Tools |
|---|---|
| Media | `upload_asset` (a file the client hands over by link, such as an image attached to or generated in a ChatGPT chat, base64, or a public URL the server downloads; returns an `asset_id`), `delete_asset` (removes it from PinBridge storage; refuses while a pin or pending scheduled pin uses it unless `confirm=true`) |
| Pins | `create_pin` (`dry_run` runs every API check, publishes nothing), `create_pins_batch`, `update_pin` (only before a pin publishes; published pins cannot be edited), `delete_pin` (Pinterest-side by default), `retry_pin` |
| Schedules | `create_schedule` (`dry_run`), `update_schedule` (edit a pending schedule in place), `cancel_schedule`, `retry_schedule` (failed → queued, or scheduled when no pin was created yet), `delete_schedule` (finished schedules only) |
| Boards | `create_board`, `update_board` (name / description / privacy; `SECRET` needs a connection made with `boards:write_secret`), `delete_board` (deletes the board and its pins on Pinterest) |
| Webhooks | `create_webhook`, `update_webhook` (partial; pause with `is_enabled=false`), `delete_webhook` |

### Lists and paging

`list_pins` and `list_schedules` return one page as an object, and publish it as the tool's MCP `outputSchema`, so a client sees every field before calling:

```json
{
  "items": [{ "id": "…", "title": "Autumn salad", "status": "published", "…": "…" }],
  "total": 57,
  "limit": 20,
  "offset": 0,
  "has_more": true
}
```

- `list_pins` items are summaries by default: id, title, status, board and account ids, `pinterest_pin_id`, `link_url`, error fields, `created_at`, `published_at` and `removed_from_pinterest_at`. Pass `detail="full"` for every field, or call `get_pin` for one pin. A full 200-row page runs to about 270k characters, which is more than most AI clients should read at once.
- `total` counts every match across all pages. To answer "how many failed pins this week?", call `list_pins(status="failed", since=…, limit=1)` and read `total`; there's no need to page through the rows.
- For the next page, repeat the call with the same filters, `q` and `sort`, and `offset = offset + limit`, while `has_more` is `true`.
- `total` is `null` only against a PinBridge API older than 1.34. `has_more` then means "this page came back full".
- `list_activity_logs` pages by cursor instead: pass `next_cursor` back as `cursor`.

### Pin templates

Pin templates are not offered over MCP for now: there are no template tools, and `create_pin`, `create_schedule` and `create_pins_batch` take an image by `image_url` or `asset_id` only. The service still holds the template code (drawing, batch pacing, `render_busy` retries), so they can come back with a revert.

### Pins deleted on Pinterest

A published pin that is later deleted on Pinterest (by hand, or with its board) keeps `status: published` and gains `removed_from_pinterest_at`. `list_pins(removed=true)` finds them. `get_pin_analytics` answers from PinBridge's stored history, and editing the pin fails with `pin_removed_on_pinterest`.

Every tool carries `readOnlyHint`, `destructiveHint`, `idempotentHint` and `openWorldHint`, so a client can decide what needs a confirmation. `destructiveHint` is true on every write that is not purely additive: the deletes, the `update_*` tools (they overwrite existing values) and `cancel_schedule` (a canceled schedule cannot be re-armed). Only creates and retries are non-destructive. Creates that mint their own idempotency key are marked non-idempotent; pass `idempotency_key` yourself to make a retry safe.

Resources: `pinbridge://accounts` and `pinbridge://accounts/{account_id}/boards`. Prompt: `publish_pin` (upload → validate → publish → measure).

### Errors

Every failure carries the API's stable `code` and a remediation sentence, for example `PinBridge API error (422) [board_not_found]: ... Fix: ...`. Two families look alike but mean different things:

- `insufficient_scope`, `account_not_permitted`: this API key's grants (scopes, account allow-list)
- `scope_missing`, `token_expired`, `token_revoked`: the connected Pinterest account; reconnect it in the dashboard

Other codes: `board_not_found`, `board_not_owned`, `board_deleted`, `board_access_denied`, `pin_removed_on_pinterest`, `quota_exceeded`, `rate_limited` (with `retry_after_seconds`), `validation_error`.

### API version

Requires PinBridge API ≥ 1.64.2 for `alt_text` on `create_schedule` and `update_schedule` (older APIs drop it without an error); ≥ 1.38 for the analytics `include_daily` switch (older APIs ignore it and return every daily row); ≥ 1.35 for the `removed` filter, `removed_from_pinterest_at` and dashboard outcomes counted by when they happened (older APIs ignore `removed`); ≥ 1.33 for the analytics `source`; ≥ 1.34 for `get_dashboard_summary`, list search (`q`), `sort` and `total`; ≥ 1.31 for `update_schedule` and `update_board`; and ≥ 1.30 otherwise. Against 1.30 to 1.33, `get_dashboard_summary` fails with `PinBridge API error (404): Not Found`, `q` and `sort` are ignored, and list `total` is `null` (`has_more` then means "this page was full"). Against an older API, `check_board_access`, `update_pin`, `delete_pin`, `dry_run`, analytics, batch and the list filters fail with `PinBridge API error (404): Not Found`, and `delete_pin` reports `reason: api_version_too_old` (record deleted, pin still live on Pinterest).

## Auth

**Bearer API key.** Send a [PinBridge API key](https://app.pinbridge.io) on every request:

```text
Authorization: Bearer pb_<64 hex characters>
```

The token is passed through to the PinBridge API; the server keeps no credential store. Keys are verified against the API on first use and cached for `PINBRIDGE_MCP_AUTH_CACHE_TTL_SECONDS`. A key's scopes (`read`, `write`, `destructive`) and Pinterest-account allow-list apply to every tool call.

**OAuth.** With no header, an OAuth-capable client discovers the authorization server through `/.well-known/oauth-protected-resource` (RFC 9728), which points at the PinBridge API. The API implements OAuth 2.1 with dynamic client registration; the user signs in, picks a workspace, and the resulting token is a PinBridge API key that shows up in their key list and can be revoked like any other. The [setup guide](https://www.pinbridge.io/docs/mcp/setup/) walks through it for Claude.

**Plan gate and quota.** `PINBRIDGE_MCP_MIN_PLAN` rejects keys whose workspace plan is below the minimum. With `PINBRIDGE_MCP_ENABLE_QUOTA=true` every tool call is checked against the workspace's weekly assistant-request quota via the API and counted afterwards. The handshake, tool listing and resource reads are never counted. Once the week's requests are used up, a tool call fails with the API's upgrade message (the plan that lifts the limit and a pricing link), so the assistant can show it to the person. Quota checks fail open if the API is unreachable.

For local `stdio` use, set `PINBRIDGE_MCP_PINBRIDGE_API_KEY` instead.

## Configuration

All settings are environment variables prefixed `PINBRIDGE_MCP_` (a `.env` file is read too; see `.env.example`).

| Variable | Default | Purpose |
|---|---|---|
| `PUBLIC_BASE_URL` | `http://127.0.0.1:57289` | Public origin of this server; used for host/origin checks and OAuth resource metadata |
| `ALLOWED_ORIGINS` | `https://grok.com,https://claude.ai,https://chatgpt.com,https://chat.openai.com` | Comma-separated browser origins accepted besides `PUBLIC_BASE_URL`; any other `Origin` gets 403 `Invalid Origin header` |
| `PINBRIDGE_BASE_URL` | `https://api.pinbridge.io` | PinBridge API to talk to |
| `PINBRIDGE_API_KEY` | unset | Key used in `stdio` mode (HTTP mode uses the incoming bearer token) |
| `VERIFY_INCOMING_API_KEYS` | `true` | Verify bearer tokens against the API before serving |
| `AUTH_CACHE_TTL_SECONDS` | `60` | How long a verified key (and its plan) is cached |
| `HOST` / `PORT` | `127.0.0.1` / `57289` | HTTP bind address |
| `STREAMABLE_HTTP_PATH` | `/` | Where the MCP endpoint is mounted |
| `ENABLE_WRITE_TOOLS` | `false` | Register the write tools |
| `MIN_PLAN` | `free` | Lowest workspace plan allowed to connect |
| `APP_BASE_URL` | `https://app.pinbridge.io` | PinBridge web app, for the links people open (connect Pinterest, pricing) |
| `ENABLE_QUOTA` | `true` | Enforce the weekly assistant-request quota (per tool call) through the API |
| `LOG_LEVEL` | `INFO` | Python log level |

## Run locally

```bash
poetry install
```

`stdio` mode (one key, one workspace):

```bash
export PINBRIDGE_MCP_PINBRIDGE_API_KEY=pb_...
poetry run pinbridge-mcp --transport stdio
```

HTTP mode:

```bash
poetry run pinbridge-mcp --transport http --host 127.0.0.1 --port 57289
```

Connect an MCP client to `http://127.0.0.1:57289/` with an `Authorization: Bearer pb_...` header. `/healthz`, the protected-resource metadata and `/.well-known/google-connected-apps` answer without auth. That last one is Google's domain check: it serves the tokens in `PINBRIDGE_MCP_GOOGLE_CONNECTED_APPS_TOKENS` and is a 404 while that is empty. To target a local API stack instead of production, set `PINBRIDGE_MCP_PINBRIDGE_BASE_URL` (for example `http://127.0.0.1:8976` for the compose stack below).

Tests and lint:

```bash
poetry run pytest
poetry run ruff check src tests && poetry run ruff format --check src tests
```

## Docker

The image installs `pinbridge-sdk` from PyPI, so it does not depend on a sibling SDK checkout. Commands run from this directory.

```bash
docker build -t pinbridge-mcp:local .
docker compose up --build mcp            # MCP only, against PINBRIDGE_MCP_PINBRIDGE_BASE_URL
```

The `full` profile also starts Postgres, Redis and the PinBridge API, worker and scheduler from the sibling `api/` checkout (it reads `../api/.env`):

```bash
cp .env.example .env
PINBRIDGE_MCP_PINBRIDGE_BASE_URL=http://api:8000 docker compose --profile full up --build
```

Ports: MCP `57289`, API `8976`, Postgres `5433`, Redis `6379`.

## Deploying

Run the ASGI app from `pinbridge_mcp.http:create_app` (the Docker `CMD` does this) behind TLS on a dedicated hostname:

- keep the MCP endpoint at `/` and `/healthz` unauthenticated for probes
- set `PINBRIDGE_MCP_PUBLIC_BASE_URL` to the public origin, or the transport-security host check rejects requests
- treat it as a stateless edge service; scale horizontally
- `nginx/mcp.pinbridge.io.conf` is the vhost used in production (host nginx proxying to the published container port)

### Automatic deploy on merge to `main`

`.github/workflows/deploy.yml` (workflow name `CI/CD`) deploys production on every push to `main`. It can also be started by hand with **Run workflow** (`workflow_dispatch`), which has a `dry_run` option that only checks the server and changes nothing.

1. **Lint And Test**: Poetry install, `ruff check`, `ruff format --check` and `pytest`. The deploy waits for this job.
2. **Deploy to arvps**: over SSH, in the production checkout `/opt/pinbridge/mcp`:
   - stop if tracked files have uncommitted changes, or if the pushed commit is not on `origin/main`
   - tag the running image as `pinbridge-mcp:rollback-<UTC timestamp>`
   - `git fetch origin main`, `git checkout main`, fast-forward to the pushed commit
   - `docker compose up -d --build mcp`
   - poll `http://127.0.0.1:57289/healthz` on the host and `https://mcp.pinbridge.io/healthz`, 30 tries 3 seconds apart each
   - if either check fails, put the rollback image back as `pinbridge-mcp:local` and run `docker compose up -d --no-build mcp`, then fail the job

Deploys run one at a time (`concurrency` group `pinbridge-mcp-production`); a running deploy is never cancelled.

Settings the workflow reads (names only, no values in the repo). They use the same names as the main app's deploy (`aiokaizen/pinbridge_api` and `aiokaizen/pinbridge-admin-v2`, `.github/workflows/ci-cd.yml`), all on this repo's `PRODUCTION` environment:

| Name | Kind | Holds |
|---|---|---|
| `SERVER_SSH_HOST` | environment variable | arvps address |
| `SERVER_SSH_PORT` | environment variable (optional) | SSH port, defaults to 22 |
| `SERVER_SSH_USER` | environment secret | SSH user on arvps that can write `/opt/pinbridge/mcp` and run Docker |
| `SERVER_SSH_PRIVATE_KEY` | environment secret | dedicated deploy key for that user (comment `github-actions pinbridge-mcp deploy`) |
| `MCP_DEPLOY_PATH` | environment variable (optional) | checkout on arvps, defaults to `/opt/pinbridge/mcp` |
| `MCP_HEALTHCHECK_URL` | environment variable (optional) | host health URL, defaults to `http://127.0.0.1:57289/healthz` |
| `MCP_PUBLIC_HEALTHCHECK_URL` | environment variable (optional) | public health URL, defaults to `https://mcp.pinbridge.io/healthz` |

Rolling back by hand, as before: `docker tag pinbridge-mcp:rollback-<timestamp> pinbridge-mcp:local && docker compose up -d --no-build mcp`.

`server.json` is the manifest for the MCP registry (`io.pinbridge/pinbridge`).

## Safety

Write tools are off by default. Production runs with them on, relying on three layers: API-key scopes and account allow-lists on the PinBridge side, `destructiveHint` on the delete tools, the `update_*` tools and `cancel_schedule` so clients confirm before calling, and `dry_run` on the publish tools so an agent can preflight for free. `delete_board` removes every pin on the board; the tool description tells agents to use `update_pin` or `delete_pin` for a single wrong pin instead.
