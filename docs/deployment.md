# RBP Central Server Deployment Guide

## 1. Prerequisites
- Docker Engine & Docker Compose v2
- Built Admin Console SPA bundle in `web/admin-console/dist/` (`pnpm --dir web/admin-console build`)
- TLS certificate + private key (`server.crt`, `server.key`) and private CA (`ca.crt`) if using an internal PKI

## 2. Generate TLS Certificates (Self-Signed Internal CA)
For lab or internal deployments without an enterprise PKI:
```bash
./deploy/scripts/gen-dev-certs.sh ./deploy/certs "DNS:localhost,IP:127.0.0.1,DNS:rbp.internal"
```
Distribute `./deploy/certs/ca.crt` to:
- **Client SDK callers**: `export RBP_CA_BUNDLE=/path/to/ca.crt`
- **Windows Worker hosts**: Import into `LocalMachine\Root` (or pass `ca_bundle_path` in worker `config.json`)

## 3. Configure Secrets & Environment
Set non-default secrets before starting production:
```bash
export POSTGRES_PASSWORD="<strong-random-pg-password>"
export RBP_INTERNAL_RPC_TOKEN="<random-64-hex>"
export RBP_SERVER_PEPPER="<random-64-hex>"
export RBP_METRICS_SCRAPE_TOKEN="<random-64-hex>"
export RBP_PUBLIC_BASE_URL="https://browser.example.com"
```
> [!WARNING]
> Never reuse default dev tokens/peppers in production. `rbp_internal` Docker network is marked `internal: true`, isolating PostgreSQL from external networks and allowing only `rbp-api` and `rbp-hub` internal communication.

## 4. Launch Central Services & Run Migrations
```bash
docker compose -f deploy/docker-compose.yml up -d --build
```
Verify readiness endpoints (inside network or via `docker compose exec`):
```bash
docker compose -f deploy/docker-compose.yml exec -T rbp-api python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/readyz').read().decode())"
docker compose -f deploy/docker-compose.yml exec -T rbp-hub python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8001/readyz').read().decode())"
```
Verify Nginx blocks `/internal/`:
```bash
curl -k -o /dev/null -w "%{http_code}\n" https://127.0.0.1:8443/internal/v1/ping   # Expect: 404
```

## 5. Bootstrap Initial Platform Admin (`bootstrap-admin`)
Run once to create the root Platform Admin and print the initial API key once:
```bash
docker compose -f deploy/docker-compose.yml exec -T rbp-api \
  rbp-control bootstrap-admin --name root-admin
```
Store the printed `rbp_...` API key safely.

## 6. Register First Windows Node
1. Sign in to `https://<gateway>/console/` with the admin API key (or call `POST /api/v1/nodes/enroll-tokens`), and generate an enrollment token (`New Enroll Token`).
2. Follow [windows-node-setup.md](file:///C:/Users/devman/Codes/PycharmProjects/Chrome-Remote-Platform/docs/windows-node-setup.md) on the Windows host using `--server-url https://<gateway>` and the enrollment token.
3. Confirm the node transitions to `ONLINE` in the Admin Console **Nodes** page within seconds.
