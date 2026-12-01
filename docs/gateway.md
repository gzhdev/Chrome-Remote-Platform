# RBP Secure CDP Gateway & Reverse Proxy Guide

## 1. Architecture & Routing

Client traffic enters through TLS termination (Nginx or Traefik) and is split by URL prefix:

| Path Prefix | Upstream | Protocol | Purpose |
|---|---|---|---|
| `/api/*` | `rbp-api:8000` | HTTPS REST | Profiles, leases, scheduling, connect-ticket issuance, admin API |
| `/ws/v1/nodes/*` | `rbp-hub:8001` | WSS | Outbound Worker control channel (`/ws/v1/nodes/control`) & data tunnels (`/ws/v1/nodes/tunnel`) |
| `/cdp/*` | `rbp-hub:8001` | WSS | Browser-level CDP gateway (`/cdp/connect?ticket=...`) |
| `/console/*` | SPA static / nginx | HTTPS | Admin Console UI |
| `/internal/*` | **Blocked (`404`)** | — | Internal RPC restricted to private service network |

## 2. CDP Tunnel Handshake & Security Controls

1. Caller obtains a short-lived one-time ticket via `POST /api/v1/leases/{lease_id}/connect-ticket`.
2. Only `ACTIVE` or `GRACE` leases issue tickets; raw tickets are high-entropy (`>= 256` bits) and central stores only HMAC-SHA256 digests (`connect_tickets.ticket_hash`).
3. Reverse proxy upgrades `wss://<public_host>/cdp/connect?ticket=<opaque>` to `rbp-hub`, using a query-free log format (`$uri` without `$args` in Nginx) so tickets are never written to access logs.
4. `rbp-hub` atomically consumes the ticket, validates lease state & `lease_epoch`, enforces at most 1 active writable connection per lease (replacing any prior client socket with close code **`4409`**), generates a `tunnel_id` + `tunnel_nonce`, and sends `OPEN_TUNNEL` over the node's authenticated control channel.
5. Within 8 seconds (`tunnel_connect_timeout_seconds`), the Windows Worker opens `/ws/v1/nodes/tunnel` with its `rbpn_` credential and `X-Tunnel-Nonce`, verifies `lease_epoch > fenced_epoch`, and connects strictly to `ws://127.0.0.1:<port>/devtools/browser/<guid>`.
6. Gateway performs zero-mutation 1:1 WebSocket frame forwarding with a 32 MiB frame limit (`1009`), 64 MiB per-direction bounded buffer backpressure, and 20s ping/pong keepalive. Timeout during pairing closes the client socket with **`4504` (`TUNNEL_TIMEOUT`)** and sends `CLOSE_TUNNEL` cleanup.

## 3. WebSocket Close Codes

| Code | Meaning |
|---|---|
| `4401` | Ticket missing, invalid, already consumed, expired, or node credential rejected |
| `4403` | Lease revoked/failed, principal disabled, cross-node spoof, or forbidden origin |
| `4409` | Replaced by a newer connection (`single active CDP connection per lease`) |
| `4410` | Lease released cleanly (`DELETE /leases/{id}`) |
| `4503` | Node or browser instance unavailable |
| `4504` | `TUNNEL_TIMEOUT` (node failed to pair `/ws/v1/nodes/tunnel` within timeout) |
| `1009` | Frame exceeded 32 MiB limit |

## 4. Reference Configurations

- Nginx: [`deploy/nginx/rbp.conf`](../deploy/nginx/rbp.conf)
- Traefik v3: [`deploy/traefik/rbp-dynamic.yml`](../deploy/traefik/rbp-dynamic.yml)
