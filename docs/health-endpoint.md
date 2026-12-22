# `GET /health`: is Odoo reachable?

An unauthenticated HTTP route that tells a monitor whether this server can reach Odoo.
Code: `src/odoo_mcp/health.py`. Tests: `tests/test_health_route.py`.

## Why

`/mcp` is answered by the MCP front-end alone. When the container loses egress to Odoo (DNS,
firewall, Odoo down), `/mcp` still answers 401 in about 10 ms and the compose healthcheck stays
green, while every tool call times out. `/health` asks Odoo itself.

## The two probes

| Request | What it does | Needs credentials |
|---|---|---|
| `GET /health` | `GET {ODOO_URL}/web/version` (Odoo's `auth='none'` endpoint, the one `OdooClient.server_version` reads). Odoo must answer JSON with a `version_info` key. | No |
| `GET /health?deep=1` | `POST {ODOO_URL}/json/2/res.users/search_count` with `{"domain": []}` and the env service credentials: the path every tool call takes. The answer must be an integer. | Yes (`ODOO_*` env) |

`deep` is on for the values `1`, `true` and `yes`. Use the default probe for frequent monitoring
and the deep probe when you also want to know that the API key still works.

## Responses

Reachable, HTTP 200:

```json
{"status": "ok", "odoo": "reachable", "latency_ms": 142, "checked_at": "2026-12-22T03:10:07+00:00"}
```

Unreachable, HTTP 503:

```json
{"status": "degraded", "odoo": "unreachable", "error": "timeout", "checked_at": "2026-12-22T03:10:07+00:00"}
```

Every response carries `Cache-Control: no-store`. `checked_at` is UTC and is the time of the
probe, not of the request, so a cached answer shows the earlier time.

| `error` | Meaning |
|---|---|
| `timeout` | No answer within `MCP_HEALTH_TIMEOUT`, or the host or network is unreachable |
| `connect_refused` | The TCP connection was refused |
| `dns` | The Odoo hostname did not resolve |
| `http_<code>` | Odoo (or a proxy in front of it) answered with that HTTP status, e.g. `http_403`, `http_502` |
| `tls` | The TLS handshake or certificate check failed |
| `bad_response` | An answer arrived but was not the expected JSON |
| `no_credentials` | Deep probe only: the env Odoo configuration is missing |
| `error` | Anything else |

## Settings

| Variable | Default | Effect |
|---|---|---|
| `MCP_HEALTH_TIMEOUT` | `3` | Seconds to wait for Odoo. The HTTP answer goes out within this time even if the probe is still blocked. |
| `MCP_HEALTH_CACHE_TTL` | `10` | Seconds a result is reused. `ok` and `degraded` results are both cached, separately for `/health` and `/health?deep=1`. |

Both are read once, when the server starts. `ODOO_VERIFY_SSL` applies to both probes.

## Security

- **No authentication.** `/health` is a FastMCP custom route, and those sit outside the MCP
  auth middleware. Anyone who can reach the port can call it.
- **Nothing identifying in the body.** It never contains the Odoo URL, database name,
  username or key: only `status`, `odoo`, `latency_ms` or `error`, and `checked_at`.
- **It cannot be used to load Odoo.** Results are cached for the TTL, and concurrent requests
  for the same mode share one probe, so Odoo sees at most one request per mode per TTL.

## Behaviour to know

- **HTTP transport only.** STDIO has no HTTP server, so there is no `/health`.
- **The compose healthcheck is unchanged.** It still probes `/mcp`, so an Odoo outage does not
  mark the MCP container `unhealthy`. Point your external monitor at `/health` instead.
- **Multi-user mode.** The default probe needs only `ODOO_URL`. The deep probe uses the env
  service account, never a registry user's credentials; without env credentials it answers
  `no_credentials`.
- **User-Agent.** The default probe sends `odoo-mcp-19-health/<version>`. Cloudflare rejects
  urllib's default signature (error 1010), which made `/health` report `http_403` while Odoo was up.

## Examples

```bash
curl -s http://127.0.0.1:8080/health
curl -s -o /dev/null -w '%{http_code}\n' 'http://127.0.0.1:8080/health?deep=1'
```
