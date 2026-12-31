# VPS deployment (Docker Compose + GitHub Actions, no Kubernetes)

**Target:** a single Linux VPS (e.g. Hostinger) running Docker Engine + Compose v2, with a domain
pointing at it. The workflow builds the image, pushes it to GHCR, then SSHes to the VPS to run DB role
bootstrap, migrations and the compose stack. TLS is handled by Caddy.

## Files

| File | Purpose |
|---|---|
| `docker-compose.prod.yml` | api / worker / outbox-relay / scheduler / postgres / redis / caddy / migrate |
| `.env.production.example` | the only env file the operator maintains on the VPS |
| `deployment/Caddyfile` | HTTPS reverse proxy for `{$DOMAIN}` |
| `deployment/provision-db-roles.sh` | creates the non-superuser app login + RLS roles before migrations |
| `deployment/bootstrap-first-account.sh` | creates the first tenant + tenant administrator via the operator token |
| `.github/workflows/deploy-vps.yml` | verify → build/push to GHCR → SSH deploy + `/readyz` gate |

## GitHub repository secrets

| Secret | Purpose |
|---|---|
| `VPS_HOST` | DNS name/IP of the VPS |
| `VPS_USER` | SSH user (must be in the `docker` group) |
| `VPS_SSH_KEY` | private SSH key for that user |
| `VPS_DEPLOY_DIR` | absolute path on the VPS, e.g. `/opt/scm-suite` |
| `GHCR_TOKEN` (optional) | PAT with `read:packages` if the GHCR package is private; omit for public packages |

The workflow uses `GITHUB_TOKEN` to push the image. It never writes `.env.production`; create it on the
VPS once from `.env.production.example` and fill every secret.

## One-time VPS preparation

```bash
sudo apt-get update && sudo apt-get install -y ca-certificates curl
# install Docker Engine + compose plugin per Docker's docs, then:
sudo usermod -aG docker "$USER"

sudo mkdir -p /opt/scm-suite && sudo chown "$USER":"$USER" /opt/scm-suite
cd /opt/scm-suite
# copy .env.production.example -> .env.production and replace every CHANGE_ME value
# point DNS A/AAAA for DOMAIN at the VPS; allow inbound 80/443 (SSH restricted to your IP)
```

## Deploy

```bash
# from a local checkout, after merging and creating a release tag:
git tag v0.1.0 && git push origin v0.1.0
# or run the "deploy-vps" workflow manually
```

The workflow runs static/tests gates, builds/pushes `ghcr.io/<owner>/scm-suite-api:<sha>`, then on the VPS:
`pull → provision DB roles → alembic upgrade head → start api/worker/outbox-relay/caddy → GET /readyz`.
`/readyz` must return 200 with `database=ok` and `redis=ok`; the deploy fails otherwise.
The deploy step recreates `api`, `worker`, `outbox-relay`, `scheduler` and `caddy` (`deploy-app.sh`).

### Job scheduler service (`scheduler`)

The `scheduler` service (`python -m app.workers.scheduler`) is the external dispatcher/cron for
`platform.job_run`: it claims queued runs (admin "run job" actions) and enqueues recurring runs from
enabled `platform.job_definition.cron_expr` rows (UTC; 46 seeded definitions per tenant, e.g.
`reporting.refresh_views` every 5 minutes), then executes the registered handler and records
`RUNNING → SUCCEEDED/FAILED/CANCELLED` with timings, attempts and result summary.

- **DB roles:** the scheduler control plane (tenant enumeration under RLS, claim/finalize, stale
  recovery, cron dedupe) uses `SCHEDULER_DATABASE_URL`, which the compose file sets from
  `MIGRATIONS_DATABASE_URL` (owner/migration role) — no extra `.env.production` key is needed.
  Handlers run on `DATABASE_URL` (`inventory_app`/`platform_app`, RLS with `app.tenant_id` per run);
  only the three partition-maintenance jobs run their handler on the owner connection because their
  contract requires parent-table ownership + schema `CREATE`. A plain app-role connection cannot
  enumerate tenants (`platform.tenant` RLS) and would silently schedule nothing, so the scheduler
  refuses to start if its control connection is neither privileged nor able to `SET LOCAL ROLE
  platform_auth`.
- **Health:** the container healthcheck is a heartbeat file refreshed after each healthy tick
  (`/tmp/scm-scheduler.heartbeat`, stale after 45s), not just a process-cmdline check; a healthy
  tick has no DB/phase failures. Logs: `docker compose ... logs -f scheduler`.
- **Operations:** `docker compose --env-file .env.production -f docker-compose.prod.yml exec
  scheduler python -m app.workers.scheduler --once` runs one deterministic tick (exit 1 if any
  claimed run ended FAILED or a phase errored). Per-job enable/disable is `platform.job_definition.
  is_enabled`; `SCHEDULER_TENANT_ALLOWLIST=<uuid,...>` stages rollout to selected tenants;
  `SCHEDULER_MAX_QUEUED_AGE_SECONDS` (default 86400, 0 disables) expires stale QUEUED backlog;
  `SCHEDULER_CONCURRENCY` (default 4). SIGTERM drains in-flight runs up to 20s, then requeues them.
  Jobs are at-least-once across a crash; handlers are idempotent sweeps/commands.
- **Health scope:** the scheduler heartbeat covers the scheduler loop + `platform.job_run` dispatch
  only; it does not indicate that `outbox-relay` is publishing events (see the `outbox-relay`
  section below). `GET /internal/deps` now reports real `jobs` queue metrics and
  `scheduler.last_tick` from `platform.job_run` (latest real run start/finish; `null` before the
  first run; `leader: "scheduler"`), plus the global outbox metrics.

### Outbox relay service (`outbox-relay`)

The `outbox-relay` service (`python -m app.core.outbox_relay`) publishes `platform.outbox_event`
rows to the Redis Stream `inventory.events` (fields: `event_id`, `event_type`, JSON `payload`).

- **DB roles / migration 0046:** the relay connects with `DATABASE_URL` (`inventory_app`, a member of
  `platform_app`) — no new DB role and no new required `.env.production` key. Migration
  `0046_outbox_relay` keeps `platform.outbox_event` append-only for every direct write: DELETE is
  always rejected and UPDATE is allowed only for the three delivery-progress columns, only when
  `CURRENT_USER` is the table/migration owner (`inventory_owner`) and a transaction-local marker
  set exclusively inside the `SECURITY DEFINER` `platform.mark_outbox_published` /
  `platform.mark_outbox_failed` functions is active. Content columns are immutable and the shared
  `platform.reject_mutation()` trigger for the other append-only tables is unchanged. The relay
  claims batches across all tenants (`platform.claim_outbox_batch`, `FOR UPDATE SKIP LOCKED`); the
  function owner bypasses RLS. Functions are owned by the migration role, pin
  `search_path = pg_catalog, platform, pg_temp`, `REVOKE ALL ... FROM PUBLIC`, and grant `EXECUTE`
  to `platform_app` only. Roles must be created before migrations (as
  `deployment/provision-db-roles.sh` already does); `inventory_app` inherits the grant through
  `platform_app`.
- **Operational/security warnings (reviewer follow-ups):**
  - **Cross-tenant claim surface:** `platform.claim_outbox_batch` is executable by `platform_app`
    (and therefore by the shared `inventory_app` relay/API login) and returns cross-tenant outbox
    payloads to the relay. The relay runs as the API app login, so any holder of that DB credential
    can call the claim function directly and read outbox rows across tenants — normal API reads
    remain RLS-scoped, and the function is the only cross-tenant path (pinned, no dynamic SQL or
    arbitrary tenant/SQL args). This is a deliberate Option-B trade-off; a dedicated relay DB
    login/role is a possible follow-up hardening (requires `provision-db-roles.sh` + compose env
    changes, outside 0046).
  - **Gate-enforced owner assumption:** the outbox append-only guard depends on runtime roles
    (`platform_app`, `platform_auth`, `finance_adapter`, `inventory_app`) never being members of
    the `platform.outbox_event` owner role (`inventory_owner`). Migration `0046_outbox_relay`
    verifies this for every existing runtime role and fails the upgrade atomically otherwise; do
    not grant owner membership to app roles in any deployment.
  - **Poison events / no DLQ:** after `OUTBOX_MAX_ATTEMPTS` (default 5) failed deliveries an event
    is skipped by the claim function without a DLQ or drop — it is never marked published and never
    deleted. It stays pending and is surfaced as `outbox.failed` in `GET /internal/deps` and
    `outbox.relay.event_failed ... poisoned=true` in logs; alert on `outbox.failed > 0` (and on
    growing `outbox.depth`/`outbox.oldest_age_s`). No automatic discard/replay of poison rows.
  - **`/internal/deps` max-attempts coupling:** the route passes a **constant** max-attempts value
    of `5` to `platform.deps_metrics`, while the relay/claim function reads `OUTBOX_MAX_ATTEMPTS`
    (default 5). If an operator overrides `OUTBOX_MAX_ATTEMPTS` only for the relay, the
    `outbox.failed` count threshold diverges from the claim skip threshold; keep the relay env at
    the default or account for the threshold difference when alerting.
- **Delivery semantics:** at-least-once. The Redis `XADD` happens before the progress mark commits,
  so a crash between the two re-publishes the event on retry; consumers must deduplicate on
  `event_id`. Rows are never deleted, content columns are immutable, and `published_at` is set
  once.
- **Failures / poison:** Redis connection/timeout errors roll the batch back without incrementing
  per-event `attempts` and retry with bounded exponential backoff + jitter
  (`OUTBOX_BACKOFF_INITIAL_SECONDS` default 0.5, `OUTBOX_BACKOFF_MAX_SECONDS` default 30; logs
  `outbox.relay.batch_failed`). Any other per-event publish failure records `attempts + 1` and a
  bounded `last_error` via `platform.mark_outbox_failed`; the batch continues with the next event.
  After `OUTBOX_MAX_ATTEMPTS` (default 5) failures the event is skipped by the claim function (never
  marked published, never deleted); it remains visible as pending, as `outbox.failed` in
  `GET /internal/deps`, and as `outbox.relay.event_failed ... poisoned=true` in logs. Alert on
  `outbox.failed > 0` or growing `outbox.depth` / `outbox.oldest_age_s`.
- **Health:** the container healthcheck reads the mtime of `/tmp/scm-outbox-relay.heartbeat`
  (override `OUTBOX_HEARTBEAT_FILE`; stale after 45s, `start_period` 45s), not the process cmdline.
  The relay refreshes it atomically after every healthy loop tick (claim + publish + progress marks
  + commit, including idle ticks) and stops refreshing while DB/Redis failures persist, so a broken
  or stalled relay becomes `unhealthy`. SIGTERM/SIGINT drains the in-flight batch and exits
  gracefully (`stop_grace_period: 20s`).
- **Operations:** structured logs `outbox.relay.started`, `outbox.relay.batch_published` (counts per
  batch), `outbox.relay.batch_failed`, `outbox.relay.event_failed`, `outbox.relay.stopped`. Other
  knobs: `OUTBOX_POLL_INTERVAL_SECONDS` (default 0.5; backlogs drain back-to-back),
  `OUTBOX_BATCH_SIZE` (default 100, max 1000), `OUTBOX_MAX_ATTEMPTS` (default 5),
  `OUTBOX_STREAM_KEY` (default `inventory.events`). After deploying the fix the existing backlog
  drains automatically (at-least-once) — check `GET /api/v1/internal/outbox/stats` (tenant) and
  `GET /internal/deps` (`outbox.depth`/`oldest_age_s`/`failed` are global, `metrics_scope:
  "global"`). `POST /internal/outbox/replay` keeps its handoff semantics (append-only audit marker
  only; it cannot reset `published_at`); backlog drain is the relay's job.
- **Rollback:** downgrading below `0046_outbox_relay` is guarded: it refuses before any DDL while
  `platform.outbox_event` has unpublished rows with recorded attempts (in-flight or poisoned), and
  otherwise restores `trg_outbox_event_append_only` to `platform.reject_mutation()`, drops the
  relay/deps/guard functions and leaves rows and partitions untouched. The pre-0046 relay code
  cannot publish, so roll back the image and migration together only after the outbox has drained.

## Create the first account (operator only)

There is **no public sign-up**. Account creation is operator-token-gated:

- `POST /api/v1/bootstrap/tenants` — creates a tenant, seeds its RBAC catalogue/roles, creates the first
  tenant administrator with a password, returns the tenant/admin ids.
- `POST /api/v1/bootstrap/users` — creates additional accounts in an existing tenant with selected roles.
- Regular `POST /api/v1/admin/users`, `POST /api/v1/admin/invitations` and tenant provisioning are also
  super-admin-token-gated when `ACCOUNT_CREATION_SUPER_ADMIN_ONLY=true` (the production default).
- The only public account lifecycle endpoint is invitation acceptance
  (`POST /api/v1/admin/invitations/{token}/accept`), which requires a valid single-use invitation.
- SSO JIT provisioning is disabled by `SSO_JIT_PROVISIONING_ENABLED=false` in production.

Run the first bootstrap from your workstation (or the VPS):

```bash
API_BASE=https://inventory.example.com \
TENANT_CODE=MAIN TENANT_NAME="Main Company" \
ADMIN_EMAIL=you@example.com ADMIN_PASSWORD='a-strong-password' \
SUPER_ADMIN_TOKEN='the value from .env.production' \
./deployment/bootstrap-first-account.sh
```

Then log in with `POST /api/v1/auth/login` using the tenant code/email/password. Add more accounts with
`/api/v1/bootstrap/users` (same token). Keep `SUPER_ADMIN_TOKEN` only in the VPS env/secret manager and
rotate it by updating `.env.production` and restarting the API.

## Operations

- **Updates:** push a new tag → workflow redeploys. Migrations run in the one-shot `migrate` service.
- **Logs:** `docker compose --env-file .env.production -f docker-compose.prod.yml logs -f api worker outbox-relay scheduler`.
- **Health:** `curl -fsS https://$DOMAIN/readyz` (Caddy) or `docker compose ... exec api python -c ...`.
- **Backups:** back up the `postgres_data` volume (and any external S3 bucket); Redis is not authoritative.
- **Rollback:** deploy a previous image tag with the same workflow/manual compose; Alembic downgrades are
  not automatic (migrations are additive; restore a backup for destructive changes).
- **Docs/spec:** `/api/v1/docs` is disabled; `/api/v1/openapi.json` requires `X-API-Key: $OPENAPI_API_KEY` (set in `.env.production`; deploy fails if missing/weak).
- **Integrations:** business endpoints accept tenant-scoped API keys created via `POST /api/v1/admin/api-keys`; send `X-API-Key: <tenant-key>`. The same tenant key can fetch the global `/api/v1/openapi.json`; `OPENAPI_API_KEY` remains an operator-wide alternative.
  if the API is private.

## Hardening checklist

- Fill every `.env.production` secret; never commit it.
- Keep `ACCOUNT_CREATION_SUPER_ADMIN_ONLY=true` and `SSO_JIT_PROVISIONING_ENABLED=false` unless you have
  an explicit exception.
- Restrict SSH to your IP; use a non-root deploy user in the `docker` group.
- Use a managed Postgres/Redis or volume backups; monitor `/readyz`, disk and container logs.
- Configure external S3 for attachments; set `S3_ENDPOINT` accordingly (the `storage` MinIO profile was
  removed from prod compose to avoid an unpinned image).
