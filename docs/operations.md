# RBP Operations Runbook: Backup, Restore & Pinned Upgrade / Rollback

## 1. Pinned Runtime Versions (Manifest)
- **Chrome for Testing (CfT)**: `157.0.8103.78` (`win64`)
- **Browser Use**: `1.0.6`
- **Playwright**: `1.52.0`
- **RBP Control Protocol**: `1.0`

These versions must only change alongside a full CDP regression pass (`tests/compat/test_playwright_cdp.py` and `tests/uat/`).

## 2. Metrics & Alerts
- Prometheus scrapes `/metrics` on both `rbp-api` (`:8000`) and `rbp-hub` (`:8001`) using either `Authorization: Bearer <RBP_AUTH__METRICS_SCRAPE_TOKEN>` or a platform-admin API key (`admin:audit`).
- Alert rules live in `deploy/prometheus/alerts.yml` with offline validation in `deploy/prometheus/alerts_test.yml`:
  ```bash
  docker run --rm -v "$PWD/deploy/prometheus:/rules" --entrypoint promtool prom/prometheus:latest test rules /rules/alerts_test.yml
  ```

## 3. Data Retention
Configured via `RBP_RETENTION__*` environment variables or config YAML and executed periodically by the `rbp-api` PostgreSQL advisory-lock leader:
- `lease_tunnel_days` (default `30`): deletes closed `tunnels` and terminal `leases` older than 30 days.
- `capture_days` (default `7`): purges capture binaries and marks rows `EXPIRED`.
- `audit_days` (default `90`): trims oldest contiguous `audit_events` rows while preserving hash continuity from the remaining head.
- Worker logs rotate at `50 MiB` and keep `14` days via `logging_setup.py`.

## 4. Central PostgreSQL Backup & Restore Drill

> [!IMPORTANT]
> Central PostgreSQL backups (`nodes`, policies, `browser_profiles` metadata, `profile_acls`, `api_keys`, `leases`, `audit_events`) MUST be backed up separately from Windows Worker node configuration (`settings.json`, DPAPI `credentials.dpapi`) and local Chrome User Data Directories (`profiles/<profile_id>/`). Never store DB dumps on Worker nodes.

### Backup
```bash
# Direct DB URL:
DATABASE_URL="postgresql://rbp:<password>@pg-host:5432/rbp" ./deploy/scripts/backup-pg.sh /var/backups/rbp

# Docker Compose container:
PG_CONTAINER=rbp-postgres PGUSER=rbp PGDATABASE=rbp ./deploy/scripts/backup-pg.sh /var/backups/rbp
```

### Restore Drill
1. Provision target PostgreSQL database (empty or target environment) and start `rbp-api` & `rbp-hub`.
2. Restore the dump:
   ```bash
   PG_CONTAINER=rbp-postgres-dr PGUSER=rbp PGDATABASE=rbp ./deploy/scripts/restore-pg.sh /var/backups/rbp/rbp-pg-YYYYMMDDTHHMMSSZ.dump
   ```
3. Run `alembic upgrade head` (idempotent verification) and check `/readyz` returns `200`.
4. Verify restored `nodes`, `browser_profiles`, and ACLs exist; confirm existing Windows Workers reconnect automatically with their DPAPI credentials and finish `NODE_SNAPSHOT` reconciliation without losing `READY` instances.

## 5. Worker & Chrome for Testing Upgrade / Rollback (Preserving Profiles)
1. **Drain Node**: via Admin Console (`Nodes -> Drain`) or `POST /api/v1/nodes/{id}/drain` until active leases finish cleanly (`instances == 0` preferred, or active leases drained).
2. **Pre-upgrade CDP Regression**: validate target CfT binary locally with `uv run pytest tests/compat/test_playwright_cdp.py`.
3. **Preserve Profile Directory**: Confirm `RBP_WORKER_DATA_DIR/profiles` is outside the CfT installation folder and NEVER deleted during upgrade.
4. **Upgrade CfT & Worker**:
   - Stop Worker scheduled task/service (`Stop-ScheduledTask -TaskName RBP-Browser-Worker`).
   - Extract new pinned CfT version into a versioned directory, e.g. `C:\rbp\cft\<version>\chrome-win64\chrome.exe`.
   - Upgrade `rbp-worker` package and update `chrome_path` in `config.json`.
   - Start Worker (`Start-ScheduledTask -TaskName RBP-Browser-Worker`), run smoke acquire + CDP test, then `Resume` node scheduling.
5. **Rollback**:
   - Drain node, stop Worker, point `chrome_path` in `config.json` back to `C:\rbp\cft\<previous_version>\chrome-win64\chrome.exe`, re-install previous Worker wheel if needed, and start Worker.
   - Verify persistent profiles under `RBP_WORKER_DATA_DIR/profiles/<profile_id>/` launch cleanly and retain saved cookies/storage.
