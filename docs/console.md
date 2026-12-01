# RBP Admin Console (`/console/`)

## 1. Authentication & Security Model
- The SPA is served same-origin under `/console/` via Nginx (`deploy/nginx/rbp.conf`), proxying `/api/` to `rbp-api:8000` and `/ws/` + `/cdp/` to `rbp-hub:8001`.
- Operators and admins authenticate with an API Key at `/console/login` (`POST /api/v1/auth/session`).
- The server issues an `HttpOnly`, `SameSite=Strict` (`Secure` in production) session cookie `rbp_session` plus a readable CSRF token cookie `rbp_csrf`.
- Every mutating console request (`POST`, `PUT`, `PATCH`, `DELETE`) attaches `X-CSRF-Token`.

## 2. Role-Based Visibility
- **Platform Admin**: Sees Nodes (with 10-second live refresh, Drain/Resume, Policy, Tags, Enroll Tokens, Credential Revocation), Instances (Targets, Screenshots, Stop/Restart), Leases & Queue (Force-Revoke requiring non-empty reason + confirmation), Profiles & ACLs, Principals/Projects/API Keys (one-time plaintext modal), and Audit Events.
- **Project Admin**: Sees Instances (project-scoped), Leases & Queue (project-scoped revoke), Profiles & ACLs, and Audit Events; platform-wide Nodes & Principal creation are hidden.
- **Operator**: Sees only owned/ACL **Profiles** and own **Leases & Queue** (with self-release); administrative navigation menus and routes are hidden and guarded both client-side and server-side.

## 3. Build & Local Development
```bash
# Regenerate OpenAPI TypeScript schema after API changes:
uv run --no-sync python -m rbp_control.openapi_export docs/openapi.json
pnpm --dir web/admin-console exec openapi-typescript ../../docs/openapi.json -o src/api/schema.d.ts

# Test, lint, and build production bundle into web/admin-console/dist/:
pnpm --dir web/admin-console test
pnpm --dir web/admin-console lint
pnpm --dir web/admin-console build
```
