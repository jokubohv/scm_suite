# Headless deployment readiness

**Verdict:** the API is deployable **as a headless service** for dev/demo/customer-sandbox use today.
It is **not turnkey production-ready** without the platform-ops items in §4; the application image,
migrations, API surface, auth and OpenAPI artifact are ready, but this repository does not contain a
production orchestrator, secret integration, DB role bootstrap, metrics stack or scheduler daemon.

## 1. What is ready

| Area | State |
|---|---|
| Headless surface | REST-only FastAPI app (no UI); `/api/v1/docs` is disabled and `/api/v1/openapi.json` requires `X-API-Key: $OPENAPI_API_KEY` in production; workers/outbox-relay are separate entrypoints. |
| Image/runtime | Multi-stage `Dockerfile`, non-root runtime user `10001:10001`, one image for API/worker/relay; `docker-compose.yml` + `docker-compose.dev.yml` for the dev stack. |
| Database | 44 Alembic migrations, single linear chain, head `0044_reporting_completeness`; RLS enabled; `scripts/up.sh`/`deploy_set.sh` run migrations. Existing environments must upgrade to `0044` (adds reporting.revenue_transaction/views; migrate before deploying the new revenue/worksheet/If-Match code). `deploy-app.sh` also revokes `platform_auth` UPDATE/DELETE on the five append-only platform tables after its existing-db grant (amended 0044 gates it; SELECT/INSERT retained). |
| Tests | **2,462 tests collected in the five suites = 2,462 pass, 0 failures, 0 skipped** — contracts 165, unit 1,178, migrations 106, integration 870, invariants 143 passed (0 skipped; run with production-like `platform_app` + `platform_auth` roles bootstrapped — the runtime-role invariant passes; on a role-less cluster it is the one conditional skip; migrations suite run sequentially because parallel temp-DB migration tests can race on the historical 0030 `ALTER ROLE platform_auth BYPASSRLS`) (head 0044 lead run after tranche 2 + review-23 fixes, UTC fresh PG17; full integration has 0 skips; security + concurrency + seed 61 passed; reviewer 23 independent run + delta verification recorded in `inventory-data-model/verification/23-tranche2-review.md`); contract lint 0 errors/0 warnings; deployment state 16/16 feature sets verified. |
| MCP | API-key-only Streamable HTTP JSON-RPC at `/api/v1/mcp`; 255 curated tools plus `scm_api_request`; discovery at GET `/api/v1/mcp`. |
| Auth | JWT access/refresh or tenant-scoped `X-API-Key`, RBAC 255 scopes, tenant isolation/RLS, Dex OIDC SSO + local fallback; deny-by-default route guards. |
| Health | `/healthz` liveness; `/readyz` now checks DB (SELECT 1 + migration head) and Redis, returning **503** when either dependency is unavailable; `/internal/deps` is a catalogued scoped operation. |
| Contracts | Runtime OpenAPI 3.1 **995 paths / 1,282 operations**, unique operationIds, 0 `x-skeleton`/`x-todo` operations, unresolved component refs = 0; committed artifact `deployment/runtime.openapi.json` with freshness test. Runtime now publishes `x-required-scopes` (1,263 scoped ops) and `x-allowlist` (11 public / 6 self-service / 2 api-key); 276 legacy aliases are `deprecated: true`. Contract aggregate == runtime (995 paths / 1,282 ops); 0 `x-skeleton` operations; optional `If-Match` on 141 operations / 107 paths (0 required; 0 gap paths), all spec-promised PATCH routes + FS-00 admin PATCH + FS-04 refresh/reason-code/bulk covered. |
| Events | 159 canonical event schemas, all implementation-backed (`x-todo` = 0); outbox relay entrypoint; Redis streams. |
| Feature flags | All deploy-dark by default; enable per tenant after deployment. Tenant provisioning seeds 202 rows (38 sequences, 136 settings, 26 flags, default count + worksheet approvals) and `app.seed.backfill` exists for existing tenants. |

## 2. OpenAPI answer

- **Use the runtime spec for clients:** `GET /api/v1/openapi.json` with `X-API-Key` in production
  (also committed as `deployment/runtime.openapi.json`, regenerated/checked by
  `python tools/export_runtime_openapi.py`). It is OpenAPI 3.1, contains only mounted operations, has
  unique operationIds and no TODO entries. Generate SDKs from this file.
- **Do not use the contract aggregate as a strict client spec without filtering:**
  `contracts/openapi/openapi.json|yaml` is the contract-first governance surface (spec declarations +
  implementation overlays: **995 paths / 1,282 operations**). It has **0 `x-skeleton`** operations: the 11 contract-only skeleton rows were removed in the Phase 4 residual
  sweep, so the aggregate now matches the runtime artifact exactly (995 paths / 1,282 operations). 276 legacy
  alias operations are `deprecated: true` in both specs.
- Regenerate/verify: `make contracts` (contract lint/generation) and
  `python tools/export_runtime_openapi.py --check`; the test
  `app/tests/contracts/test_runtime_openapi_spec.py` enforces freshness.
- `/api/v1/docs` is disabled. `/api/v1/openapi.json` requires `X-API-Key` in production; accepted
  keys are the deployment-wide `OPENAPI_API_KEY` or any active tenant API key. Business endpoints
  accept a tenant API key (`X-API-Key`) or bearer JWT.

See `deployment/VPS-DEPLOYMENT.md` for the VPS Docker Compose + GitHub Actions deployment and the operator-only account bootstrap flow.

### Account creation policy

- There is **no public sign-up**. The public allowlist contains only login/SSO start/providers and
  invitation acceptance; an invitation cannot be created without an authorised admin path.
- Operator-only endpoints `POST /api/v1/bootstrap/tenants` and `POST /api/v1/bootstrap/users` require
  `X-Super-Admin-Token: <SUPER_ADMIN_TOKEN>` (or Bearer). Missing/invalid token → 401; unset/short
  configured token → 503 (`BOOTSTRAP_DISABLED`).
- Set `ACCOUNT_CREATION_SUPER_ADMIN_ONLY=true` in production: tenant-admin user/invitation creation and
  tenant provisioning then also require the operator token. Use the bootstrap endpoints for first-account
  and additional-account creation, then log in normally.
- Set `SSO_JIT_PROVISIONING_ENABLED=false` in production so SSO login cannot auto-create accounts.

## 3. Minimal headless run (dev/sandbox)

```bash
cp .env.example .env                    # dev placeholders only; replace secrets
COMPOSE_PROJECT_NAME=inv-dev scripts/up.sh --profile dev --wait
docker compose run --rm api alembic upgrade head
curl -fsS localhost:8000/healthz
curl -fsS localhost:8000/readyz
curl -fsS -H "X-API-Key: $OPENAPI_API_KEY" localhost:8000/api/v1/openapi.json > runtime.openapi.json
python -m app.seed.cli --profile sqlalchemy --tenant system   # optional reference data
```

Production services to run: `api` (behind a TLS gateway), `worker`, `outbox-relay`, PostgreSQL 16,
Redis 7, S3-compatible object storage, and the tenant IdP/Dex issuer.

## 4. Required before production

1. **Orchestration:** provide Kubernetes/Helm or a production Compose/ECS deployment with TLS ingress;
   only the dev compose stack is in-repo (`scripts/deploy_set.sh` deliberately does not touch
   staging/prod).
2. **Secrets:** inject DB/Redis/S3/JWT/Dex secrets from a secret manager; never use `.env.example`
   values. Rotate the JWT signing key and set the real issuer/audience.
3. **Database roles/RLS:** create login roles and `platform_app`, `platform_auth`, `finance_adapter`
   before migrations; connect the app as a scoped login granted the app roles (not a superuser).
   Migrations grant conditionally only when these roles exist. Use a pooling proxy or per-request
   `SET app.tenant_id` as designed for RLS. **R-11:** after roles exist (existing env or fresh
   rebuild), run `deployment/deploy-app.sh` or `GRANT SELECT, INSERT, UPDATE, DELETE ON
   platform.idempotency_key TO platform_app` — the shared idempotency guard may `DELETE` a
   reservation on error responses and 0003's grant helper only grants SELECT/INSERT/UPDATE.
4. **Migration job:** run `alembic upgrade head` as a pre-deploy job (do not auto-migrate in every API
   replica); verify `/readyz` reports the expected head.
5. **Scheduler:** run an external scheduler/leader that enqueues the seeded cron jobs; the worker
   registry handles 49 implemented jobs, but 10 no-ops remain external/payload-driven. Without a
   dispatcher, scheduled jobs will not run. The seeded cron metadata lives in `platform.job_definition`
   (e.g. `ledger.reconcile_balances` = `15 2 * * *`, timeout 1800s). A dispatcher entry per due job is
   the real worker CLI, e.g.:

   ```
   python -m app.worker --job ledger.reconcile_balances --tenant <tenant_uuid> --payload '{}'
   ```

   (`app.worker` resolves the seeded name through the central registry and runs one tenant-scoped
   transaction with the advisory lock/timeout/retry envelope; `platform.jobs.scheduler` remains a
   documented no-op because dispatch is external.) The `ledger.reconcile_balances` job is exercised
   this way on a rebuilt database by `app/tests/integration/phase3/test_worker_reconcile_balances_evidence.py`.
6. **Observability:** add metrics/tracing/access-log shipping and alerting for `/readyz`, outbox depth,
   worker failures and DB/Redis saturation. Structured logs/correlation IDs exist; there is no
   Prometheus `/metrics` endpoint.
7. **Availability/scale:** run multiple API replicas behind the gateway; workers can scale by queue;
   advisory locks provide singleton semantics. Configure DB/Redis HA and backups.
8. **IdP/SSO:** replace the dev Dex issuer with the production IdP per tenant and set redirect URIs;
   local login can serve as break-glass.
9. **Feature enablement:** after deploy, enable the deploy-dark flags per tenant and run
   `app.seed.backfill` for pre-existing tenants.
10. **Dependencies:** pin/scan images (Postgres, Redis, MinIO, Dex) and set resource limits.

## 5. Known limitations that affect production planning

- 0 contract-first skeleton operations remain; the contract aggregate matches the runtime spec exactly.
- 3 owner-blocked FS-00 events have no producer (`document.closed`, `document.reversed`,
  `finance.journal_intent.recorded`; the latter's writers live in FS-08/FS-13).
- FS-04 transaction/line tables are not partitioned; review volume expectations and add a plan-approved
  partitioning migration before very large ledgers.
- Some FS-04 approval/flag/data-scope enforcement is simplified, and 10 job no-ops are
  external/payload/migration-driven.
- Dev DB lacks runtime grant roles, so grant-level probes are skipped locally.
- Contract aggregate and runtime both have 0 `x-skeleton` operations; use the runtime spec for SDK generation.
- The runtime artifact omits 8 live hidden admin alias routes (`/api/v1/admin/attachments*`,
  `/api/v1/admin/document-links*`) plus the hidden `/openapi.json` route: live `create_app()` has additional mounted routes vs the 1,282 documented runtime operations. They remain mounted/API-key protected; use the
  live app if you need them, not the exported spec.
