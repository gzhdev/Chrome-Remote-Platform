# RBP V1 Quality Gates & Definition of Done (DoD) Release Checklist (SRS §12.2 & §14)

## 1. Quality Gates (SRS §12.2)

| Gate | Status | Verification Evidence |
|---|---|---|
| **Architecture Gate** | VERIFIED | Protocol envelopes (`rbp-protocol`), state machines, profile ownership locks, epoch fencing, and CDP tunnel pair protocol implemented and reviewed cleanly (`mypy --strict packages`, `ruff check`). |
| **PoC Gate** | PASSED | PoC committed on `dev` (`d8739a5`); Chrome for Testing `157.0.8103.78` + Playwright `1.52.0` + Browser Use `1.0.6` validated. |
| **Functional Gate** | VERIFIED | All control-server, windows-worker, rbp-sdk, compat (`Browser Use 1.0.6` + `Playwright`), Admin Console SPA (`Vitest` + `Playwright E2E`), and automated UAT cases (`docs/reports/uat-report.md`) passed; OpenAPI exported to `docs/openapi.json` & TS client generated. |
| **Performance Gate** | PARTIAL (Single-Node) | Single-node progressive 1 / 2 / 4 Chrome load test passed and recorded in `docs/reports/single-node-stress-report.md`. Multi-node 6-node × 4-Chrome (24-concurrent, 60-minute) soak & cluster test (`19.4`, `UAT-017`, `UAT-018`) requires dedicated 6-VM cluster & 60m window. |
| **Release Gate** | VERIFIED (Pre-Signoff) | Security regression suite (`docs/reports/security-regression-report.md`), Compose + Nginx TLS E2E (`12.8`, `15.6`, `18.1`, `18.2`), and PG backup/restore drill (`17.5`) passed. |

## 2. Definition of Done (SRS §14)

- [x] **Unified SDK & Gateway access**: `packages/rbp-sdk` (`RbpClient` / `RbpAsyncClient`) drives Windows Chrome through central `/cdp/connect`.
- [x] **Outbound-only Windows Worker & isolation**: Worker dials outbound `/ws/v1/nodes/control` and `/ws/v1/nodes/tunnel`; configurable capacity (default 4), isolated `profiles/<uuid>` directories, NTFS junction & path-traversal rejection.
- [x] **Central Registry, Scheduling, Auth, ACL, Exclusive Lease**: PostgreSQL-backed registry, RBAC + Profile ACLs, `Idempotency-Key`, FIFO queue, LRU eviction, epoch fencing.
- [x] **Browser Use 1.0.6 & Playwright CDP**: Multi-tab navigation, clicks, target screenshots, and `keep_alive=True` verified; Agent exit preserves Chrome `READY`.
- [x] **Crash Recovery & Fencing Invariants I1–I4**: Fault injection verified (`docs/reports/fault-injection-report.md`) across `rbp-api` restart, `rbp-hub` restart, dual restart, dropped RPC/NOTIFY, node disconnect, Worker crash recovery, Chrome crash, and Session 0 loss.
- [x] **Admin Console, Observability, Deployment & Runbooks**: Vue 3 SPA at `/console/`, protected `/metrics`, JSON structured logs with redaction, 7/30/90-day retention, `deploy/docker-compose.yml`, `docs/deployment.md`, `docs/operations.md`, `docs/console.md`, `docs/windows-node-setup.md`.
- [ ] **External / Human Gates Pending Sign-Off**:
  - Task `2.3`: GitHub PR CI execution (no remote GitHub PR triggered locally)
  - Task `17.3`: `promtool test rules` execution on `deploy/prometheus/alerts_test.yml` (rules written, `prom/prometheus` container pull timed out in offline/mirror environment)
  - Task `19.4`: 6-node × 4-Chrome 60-minute cluster stress benchmark
  - Task `19.6`: Human release review sign-off

## Sign-Off

- **Technical Reviewer**: ________________________  Date: ____________
- **Operations / Security**: _____________________  Date: ____________
