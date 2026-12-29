# Phase 0 — Effective posting freeze / kill switches

**Status:** implemented and unit-tested on `main` @ `8058075` (working tree; no commit/push, no production
database, no production credentials). **The switches are not enabled anywhere by this change** — they are
checked into code default-OFF. Turning them on for the real target stack is an operational action (see §6).
**Date:** 2026-12-23 (America/New_York).
**Source:** [`../GAP-REMEDIATION-PLAN.md`](../GAP-REMEDIATION-PLAN.md) Phase 0 step 3 (G-17); widened scope per
[`../verification/06-data-model-flow-review.md`](../verification/06-data-model-flow-review.md) MAJ-1/MAJ-2/M-22/M-24
and [`../verification/07-review06-post-fix-recheck.md`](../verification/07-review06-post-fix-recheck.md).

Implementation:

| File | Contents |
|---|---|
| [`app/core/config.py`](../../app/core/config.py) | `posting_freeze: str = ""` (env `POSTING_FREEZE`) |
| [`app/core/posting_freeze.py`](../../app/core/posting_freeze.py) | parsing/validation, scope rules, `PostingFrozenError`, `guard_job_posting` |
| [`app/api/main.py`](../../app/api/main.py) | `PostingFreezeMiddleware` + 409 `application/problem+json` response |
| [`app/core/jobs/handlers.py`](../../app/core/jobs/handlers.py) | top-of-handler guards on the four posting jobs |
| [`app/tests/unit/phase0/`](../../app/tests/unit/phase0) | parsing/matching, HTTP (no DB/auth), job/worker tests |

---

## 1. Why these switches

The existing per-tenant feature flags are not an effective Phase 0 freeze (G-17): no ledger feature flag is enforced,
the costing flag blocks whole route families including reads, and no flag stops the worker job handlers or
procurement's landed-cost bridge. This change adds a **process-wide, env-driven, explicit allow-list of posting
scopes** that is independent of tenant flags:

* **Default OFF** — `POSTING_FREEZE` unset/empty means zero behaviour change.
* **Reads stay open** — `GET`, `HEAD`, `OPTIONS`, `TRACE` are never blocked; `/healthz`, `/readyz`, reports, list/detail
  reads and every unrelated route are untouched.
* **Explicit, not silent** — every blocked HTTP command returns `409` with `application/problem+json`, code
  `POSTING_FROZEN` and the matched `scope`; the four job handlers raise `PostingFrozenError` at entry and the worker
  marks the job failed. Nothing is silently dropped or skipped.
* **Fail closed on misconfiguration** — an unknown `POSTING_FREEZE` token (e.g. `import.post`, or bare `all`) raises
  `PostingFreezeConfigError` at app creation / guard time; a typo cannot silently leave posting open.
* **Narrow** — only the exact method+path pairs in §4 (plus the manufacturing write family, explicitly documented) are
  blocked. This is **not** a general "freeze all writes" switch.

---

## 2. Configuration

| Env | Setting | Default | Meaning |
|---|---|---|---|
| `POSTING_FREEZE` | `Settings.posting_freeze: str` | `""` | Comma-separated scope names; case-insensitive, whitespace around items ignored. Empty = no freeze. |

```bash
# one family
POSTING_FREEZE=imports.post
# several families
POSTING_FREEZE=imports.post,costing.revaluation.post,costing.cogs_adjustment.post,landed_cost.direct_post
# umbrella: expands to all nine explicit scopes below (NOT "all writes", never reads)
POSTING_FREEZE=all_posting
```

Rules (implemented in `PostingFreeze.parse`):

* Tokens are split on `,`, trimmed, lower-cased, de-duplicated; empty items are ignored.
* Valid tokens = the nine explicit scopes in §4 plus `all_posting`.
* **`all` is deliberately NOT accepted** (it is ambiguous and could be read as including reads); use `all_posting` or
  list the scopes. Unknown tokens raise `PostingFreezeConfigError` with the full valid list.
* `all_posting` expands to exactly the nine scopes in §4; combining it with explicit scopes is allowed.
* The API app parses/validates the setting in `create_app()` and holds that parsed snapshot for its lifetime.
  The job guard reads the cached settings when the handler runs. **Changing the env therefore requires restarting both
  the API and the worker process(es).** There is no DB/Redis-backed dynamic toggle; all replicas must be restarted
  with the same value (see §8).

`public_dict()` was intentionally not changed (no new diagnostics surface); no read-only "freeze status" endpoint was
added. Verify a process by probing it (§7). `POSTING_FREEZE` is not yet documented in `.env.example` or the deployment
manifests — see §10.

---

## 3. Enforcement point

### 3.1 HTTP gate (before auth, validation and DB)

`PostingFreezeMiddleware` is registered **inside** `RequestContextMiddleware` and **outside** the router/dependency
stack (`create_app`, `app/api/main.py`). Consequences:

* Frozen commands are rejected **before** authentication, request-body validation, idempotency lookup and any DB call
  (a frozen `POST` with no credentials/body returns `409`, not `401`/`422`).
* `RequestContextMiddleware` still runs, so the response carries `X-Request-ID` / `X-Trace-ID` and the normal
  `request.completed` log line.
* Matching is on uppercase HTTP method + URL **path** (query ignored), anchored to the full path. Trailing slashes are
  stripped before matching so `/post/` cannot bypass; path matching is case-sensitive; URL percent-decoding has already
  been applied by ASGI (`request.url.path`). Non-safe methods are checked against the rule sets below; safe methods
  return immediately.
* `Idempotency-Key` handling is below the middleware: while a scope is frozen, replaying a previously-succeeded request
  with the same key also returns `409 POSTING_FROZEN` (the idempotency store is not consulted). Blocked attempts are
  logged like any request but create no DB audit row.

Example response (`POST /api/v1/imports/{id}/post` with `POSTING_FREEZE=imports.post`):

```http
HTTP/1.1 409 Conflict
content-type: application/problem+json
x-request-id: <echoed valid X-Request-ID or generated req_...>
x-trace-id: <trace id>
```

```json
{
  "type": "about:blank",
  "title": "POSTING_FROZEN",
  "status": 409,
  "code": "POSTING_FROZEN",
  "message": "posting is frozen for scope 'imports.post' by the operator POSTING_FREEZE switch; reads and unrelated commands remain available",
  "detail": "posting is frozen for scope 'imports.post' by the operator POSTING_FREEZE switch; reads and unrelated commands remain available",
  "scope": "imports.post",
  "details": [
    {"scope": "imports.post", "method": "POST", "path": "/api/v1/imports/<id>/post", "configured": ["imports.post"]}
  ],
  "correlation_id": "<same as X-Request-ID>",
  "trace_id": "<same as X-Trace-ID>"
}
```

`detail`/`message` are the same string; `scope` is the matched family (not `all_posting` when the umbrella is set);
`details[0].configured` shows what the operator actually configured (e.g. `["all_posting"]`). No `Retry-After` is sent:
this is an operator action, not a transient throttle.

### 3.2 Jobs

The handlers `ledger_import_process_job`, `costing_cogs_true_up_job`, `costing_landedcost_allocate_job` and
`costing_standards_revalue_job` call `guard_job_posting("<seed name>")` as their **first statement**, before importing/
constructing services or issuing any posting query:

| Seeded job | Guarded scope | Exception |
|---|---|---|
| `ledger.import.process` | `imports.post` | `PostingFrozenError` (`code="POSTING_FROZEN"`, `.scope`, message names the job) |
| `costing.standards.revalue` | `costing.revaluation.post` | same |
| `costing.cogs.true_up` | `costing.cogs_adjustment.post` | same |
| `costing.landedcost.allocate` | `landed_cost.direct_post` | same |

`PostingFrozenError` is a plain `RuntimeError`, **not** a `*_DISABLED`/`DOMAIN_DISABLED` error, so the worker does not
turn it into `status="skipped"`. `JobWorker.run_job` catches it, retries per `platform.job_definition.max_attempts`
(worker default 3 when no definition/`--no-definition`), then raises `JobExecutionError`; the CLI prints
`{"job": "...", "status": "failed", "error": "...", "attempts": N}` and exits **1**. The worker still opens its
tenant-scoped transaction, reads the job definition and takes the singleton advisory lock before invoking the handler;
the guard stops the handler before any posting work, not before those envelope operations.

---

## 4. Exact scope → HTTP / job map

Every HTTP path was checked against `deployment/runtime.openapi.json` (including alias paths). `{id}` stands for one
path segment; canonical parameter names (`{revaluation_id}`, `{landed_cost_id}`, `{version_id}`, `{inspection_id}`) and
the alias `{id}` paths are both matched because the segment is a wildcard.

| Scope | Blocked HTTP commands (non-safe methods) | Guarded job | Notes / explicitly NOT blocked |
|---|---|---|---|
| `imports.post` | `POST /api/v1/imports/{id}/post`, `POST /api/v1/imports/{id}/retry` | `ledger.import.process` | R-01/R-08: both post and retry share the broken `post_import`. `POST /api/v1/imports` (create) and `POST .../{id}/validate` stay open. |
| `costing.revaluation.post` | `POST /api/v1/cost-revaluations/{id}/post`, `POST /api/v1/cost-revaluations/{id}/reverse` | `costing.standards.revalue` | `submit` and `approve` are pre-posting state transitions (no ledger effect) → **not** blocked. |
| `costing.cogs_adjustment.post` | `POST /api/v1/cogs-adjustments/{id}/post`, `POST /api/v1/cogs-adjustments/{id}/reverse` | `costing.cogs.true_up` | `submit`/`approve` stay open; create stays open. |
| `landed_cost.direct_post` | `POST /api/v1/landed-costs/{id}/post`, `POST /api/v1/landed-costs/{id}/reverse` | `costing.landedcost.allocate` | Direct landed-cost document path only. `submit`/`approve`/`void` and `/allocations/approve` (approve alias) stay open. **Procurement-originated landed bridge is NOT blocked** — see §9. |
| `manufacturing.post` | **any** `POST`/`PUT`/`PATCH`/`DELETE` under `/api/v1/work-orders`, `/api/v1/work-order-operations`, `/api/v1/work-order-components`, `/api/v1/assembly-builds`, `/api/v1/assembly-unbuilds`, `/api/v1/wip-transactions` (all subpaths; includes draft create/PATCH, `mass-create`, `firm`, `release`, `issue`, `backflush`, `complete`, `close`, `void`, `reopen`, operation `complete`, assembly `post`/`reverse`/`unbuild`, WIP `post`/`reverse`) | none | T-15..T-19 writers live across this family, so the whole **mutating** family is frozen while enabled; all `GET`s (list/detail/components/operations/wip-balance) pass. `/api/v1/assemblies/...` (PATCH/explode), BOMs/routings and `/api/v1/work-centers` are **not** in this scope. |
| `wms.post` | `POST /api/v1/putaway-tasks/{id}/complete`, `POST /api/v1/replenishment-tasks/{id}/complete`, `POST /api/v1/status-change-tasks/{id}/complete` | none | T-29/T-30 posting only happens at `complete` (T-30 for status-change tasks). `putaway-tasks/generate`, `start`, `assign`, `cancel`, `exception`, `status-change-tasks` create, replenishment plans/calculations stay open. |
| `quality.post` | `POST /api/v1/quality/inspections/{id}/hold`, `POST /api/v1/quality/inspections/{id}/release-hold` | none | Only these two quality actions post T-30 (`app/modules/quality/service.py:1059,1147`). `start`/`results`/`complete`/`waive`/`cancel` stay open. |
| `distribution.post` | `POST /api/v1/inventory/distributions/{id}/post`, `POST /api/v1/inventory/distributions/{id}/reverse` | none | T-09 bootstrap distribution posting. Create/`approve` stay open. |
| `cost_version.activate` | `POST /api/v1/cost-versions/{id}/activate` | none | `activate_version` writes `standard_cost` rows and emits `standard_cost.revalued` (no T-24 yet, M-24). `POST /cost-versions` create, `planned-standards`, and `approve` (only approves planned standards; no posting) stay open. |

**`all_posting`** = all nine scopes in the table above, nothing else. It does **not** block procurement receipts/bills,
counts, adjustments, transfers, consignments or other ledger-writing families, and it never blocks a read.

**Unknown / unmapped paths are never blocked.** Matching is exact (not substring/prefix on a name): e.g.
`/api/v1/imports-archive/...`, `/api/v1/imports/{id}/post/extra`, `/api/v1/work-ordersX/...` and
`/api/v1/notifications/...` pass through. A path not listed above is out of scope.

---

## 5. Verification of the change in this workspace

No production or integration database was used. Tests use `TestClient(create_app())` with no credentials/body: a
frozen command is proven to be interrupted before auth/DB; a non-frozen command shows the normal 401 (not asserted as
an auth contract).

Commands run (from `/Users/jokubo/Documents/hive/scm_suite`):

```bash
ruff check app/core/posting_freeze.py app/core/config.py app/api/main.py app/core/jobs/handlers.py \
  app/tests/unit/phase0
# All checks passed!

python3 -m pytest app/tests/unit/phase0 -q -o addopts=""
# 189 passed in 20.40s
```

What the 189 tests cover:

* `test_posting_freeze.py` — empty/default OFF; explicit scopes, case/space/dedupe; `all_posting` expansion; rejection
  of `all` and unknown scopes; every frozen method+path pair (matched by its scope and by `all_posting`, and **not**
  matched by any other scope); a large non-frozen matrix (GET/HEAD/OPTIONS, pre-posting transitions, draft creation,
  unrelated writes, procurement postings, near-miss prefixes, extra path segments); trailing-slash bypass; job scope
  map; `guard_job_posting` raise/no-raise behavior.
* `test_posting_freeze_http.py` — each scope returns `409 application/problem+json` with the documented envelope and
  `scope` for every frozen command in that scope; correlation IDs echoed; the block happens without credentials/body
  (before auth/DB); frozen scope does not block other scopes or reads; trailing-slash HTTP request blocked; default OFF
  (unset and whitespace-only) yields not-frozen; `all_posting` blocks all nine families while reads/pre-posting/
  unrelated writes are not 409; invalid env fails `create_app()` loudly.
* `test_posting_freeze_jobs.py` — each of the four handlers raises `PostingFrozenError` at entry (scope + job name);
  `JobWorker` turns it into `JobExecutionError` (failed, not skipped/succeeded), including retry-then-fail; with the
  setting off the handler is not blocked by the freeze guard.

Adjacent app/job tests were also run (they are unrelated to this change except shared app/job code):
`test_smoke_health.py`, `test_api_errors.py`, `test_router_registration.py`, `test_error_correlation.py`,
`core_services/jobs/test_registry.py`, `harness/test_conftest_fixtures.py`, `unit/api/` →
first run **28 passed, 1 pre-existing DB-dependent failure** (`test_registry_covers_every_live_seeded_job_name`: the
locally reachable test database has no `platform.job_definition`); re-run with that DB test deselected →
**28 passed, 1 deselected in 45.05s**. The failure is environmental, not in this diff.

No commit, push, migration, data change or production action was performed.

---

## 6. Enabling on a target stack (operational action — NOT performed here)

This document and the code do **not** enable any freeze. To freeze a real deployment:

1. **Decide the scope set with the Phase 0 owner.** Start narrow or use the explicit nine-scope list; remember
   `landed_cost.direct_post` does not stop procurement's bridge and `all_posting` is only these nine scopes.
2. **Set `POSTING_FREEZE` on every API instance and every worker process** that can post, using the same value.
   Example for a Docker Compose-style deployment: add to the `environment:` of both the API and worker services:
   `POSTING_FREEZE: "imports.post,costing.revaluation.post,costing.cogs_adjustment.post,landed_cost.direct_post,manufacturing.post,wms.post,quality.post,distribution.post,cost_version.activate"`
   (or `POSTING_FREEZE: "all_posting"`). Do not put it only on the API: the worker would keep posting.
   No compose/manifest/`.env.example` change is part of this change (see §10).
3. **Restart all API and worker replicas** so each parses the new env (API validates it at startup; an invalid token
   makes the app fail to start). During a rolling restart some replicas are still unfrozen — freeze the whole fleet
   before relying on it, or stop writes.
4. **Verify** with §7 (409 probe + a read + an unrelated command + a job invocation).
5. **Record** who enabled which scopes, when, and the rollback owner (GAP Phase 0 step 5).

---

## 7. Verify a deployment is actually frozen

```bash
API=http://localhost:8000
ID=00000000-0000-0000-0000-000000000001   # any syntactically valid id; the gate runs before lookup

# A. Frozen command -> 409 application/problem+json (no credentials needed; runs before auth)
curl -sS -i -X POST "$API/api/v1/imports/$ID/post" | sed -n '1,18p'
# expect: HTTP/1.1 409 Conflict; content-type: application/problem+json;
#         body "code":"POSTING_FROZEN", "scope":"imports.post", "status":409
curl -sS -o /dev/null -w 'frozen POST -> %{http_code}\n' -X POST "$API/api/v1/imports/$ID/post"
# expect: frozen POST -> 409

# B. Reads stay available (never 409). /healthz needs no auth; a protected read uses normal auth.
curl -sS -o /dev/null -w 'healthz -> %{http_code}\n' "$API/healthz"                   # expect: 200
curl -sS -o /dev/null -w 'read imports -> %{http_code}\n' -H "X-API-Key: $API_KEY" "$API/api/v1/imports/$ID"
# expect: the normal read response (200/404/etc.), never 409 POSTING_FROZEN
curl -sS -o /dev/null -w 'read work-orders -> %{http_code}\n' -H "X-API-Key: $API_KEY" "$API/api/v1/work-orders/$ID"
# expect: normal read, never 409

# C. Pre-posting/unrelated commands are not frozen
curl -sS -o /dev/null -w 'validate (pre-posting) -> %{http_code}\n' -X POST "$API/api/v1/imports/$ID/validate"
# expect: normal auth/validation response (401 without credentials), never 409
curl -sS -i -X POST -H "X-API-Key: $API_KEY" "$API/api/v1/cost-revaluations/$ID/approve"
# expect: normal auth/state/etc. response, never "POSTING_FROZEN"

# D. Scope isolation: with only imports.post frozen, another family's post is not frozen
curl -sS -o /dev/null -w 'other scope -> %{http_code}\n' -X POST "$API/api/v1/cost-revaluations/$ID/post"
# expect: normal auth/state response (401 without credentials), never 409 POSTING_FROZEN
```

If a frozen command returns anything other than `409 POSTING_FROZEN` (e.g. `401`), the running process did not get the
env/restart; check each replica's environment and that it was restarted. To verify `all_posting`, repeat A for a
representative command per family (see §4 table).

**Job verification** (run in the worker's environment, or with the env set for this invocation; `--no-definition`
uses the worker-default 3 attempts, without it the DB job definition's `max_attempts` applies):

```bash
POSTING_FREEZE=imports.post python -m app.worker --job ledger.import.process --tenant "$TENANT_ID" --no-definition
echo "exit=$?"
# expected (failure, not success/skip):
# {"job": "ledger.import.process", "status": "failed", "error": "job 'ledger.import.process' failed after 3 attempt(s): job ledger.import.process blocked: posting is frozen for scope 'imports.post' ...", "attempts": 3}
# exit=1
```

The worker logs `job.attempt_failed` per attempt. A read-only job (e.g. `ledger.reconcile_balances`) is **not**
guarded and still runs; only the four posting handlers in §3.2 are.

---

## 8. Rollback

No schema/data change is involved. To roll back the freeze:

1. Remove the scope(s) from `POSTING_FREEZE` (or `unset POSTING_FREEZE` / set it to `""`) on **all** API and worker
   processes.
2. Restart all of them.
3. Re-run the §7 probe: a previously frozen `POST .../imports/{id}/post` should now be handled normally (e.g. 401
   without credentials or the normal auth/validation/state response with credentials) and must not return
   `POSTING_FROZEN`.

Removing the env is sufficient; reverting the code is only needed if the code itself is being withdrawn. Because the
default is empty, a deploy without `POSTING_FREEZE` is behaviourally identical to before this change. If only one
scope is misbehaving, remove just that token and restart both API and worker — leaving the other scopes frozen.

---

## 9. What is NOT covered (read before relying on the freeze)

* **Reads are never blocked** — by design (measurement/verification must keep working). `all_posting` never freezes
  `GET`/`HEAD`/`OPTIONS`/`TRACE` or `/healthz`, `/readyz`, reports.
* **Pre-posting lifecycle commands** — `submit`/`approve`/`validate`/draft create/`void`/`cancel`/`planned-standards`/
  `allocations` etc. are not posting and stay open (see §4 notes). They can still change document state; they do not
  post ledger/cost effects.
* **Procurement landed bridge (and procurement posting in general)** — **not blocked**, even with `all_posting`.
  `POST /api/v1/item-receipts/{id}/post` (estimated T-27), `POST /api/v1/vendor-bills/{id}/post` (actual T-26/T-04/
  T-05/T-06) and `POST /api/v1/vendor-credits/{id}/post` (reversals) call `CostingService.transition_landed_cost` /
  ledger posting directly from `app/modules/procurement/service.py` (e.g. `_post_landed_cost_value_only` at :4460,
  `_post_actual_landed_cost_for_bill`), not via `/api/v1/landed-costs/{id}/post`. `landed_cost.direct_post` only
  matches the direct costing document endpoints, and `costing.landedcost.allocate` only sweeps APPROVED landed-cost
  documents. **If procurement-originated landed/receipt/bill posting must be stopped, add a procurement scope or stop/
  gate those endpoints separately (follow-up, not in this change).**
* **Other posting families outside the nine scopes** — counts approval/auto-post (T-20..T-22), manual adjustments/
  worksheets (T-01..T-03), transfers and transfer orders (T-10/T-11), consignment (T-12/T-13/T-28), purchase orders,
  special orders, and any other ledger-writing command not in §4 are **not** blocked by these switches.
* **Internal / non-HTTP writes** — direct service calls (scripts, admin tooling, tests, ad-hoc Python), event/outbox
  consumers, SQL, migrations and any write that does not pass through the FastAPI ASGI app bypass the middleware.
  `all_posting` is not a database lock.
* **Jobs other than the four guarded handlers** — the 57 seeded jobs include other sweeps/commands; only
  `ledger.import.process`, `costing.standards.revalue`, `costing.cogs.true_up`, `costing.landedcost.allocate` are
  guarded here. Read-only reconcile jobs remain runnable. Any future job that posts must add `guard_job_posting` +
  a `JOB_SCOPES` entry (an unmapped name raises `PostingFreezeConfigError`).
* **MCP** — `/api/v1/mcp` itself is not a frozen path. MCP `tools/call` / `scm_api_request` proxy through
  `httpx.ASGITransport(app=request.app)` back into the same FastAPI app, so the HTTP gate should apply to proxied
  posting commands as a second pass; this is architectural (not covered by the DB-free tests here). A different MCP
  deployment that calls services directly would bypass the gate.
* **Per-process, not fleet-wide** — the setting is env parsed at process start. A worker without the env keeps
  posting; a replica not restarted keeps its old value. There is no DB-backed toggle, no propagation, no automatic
  expiry and no audit record of who set it.
* **Idempotency replay** — blocked by middleware before the idempotency store (see §3.1): a retry of an
  already-succeeded request with its old `Idempotency-Key` returns 409 while frozen.
* **Syntax-level only** — the gate matches method+path. It cannot know whether a given pre-posting command will
  eventually post; that is why the scope map is an explicit allow-list of known writers, verified against
  `deployment/runtime.openapi.json`. New posting routes added later must be added to `_SCOPE_RULES` and this table.

---

## 10. Follow-ups (not done here; outside the write scope)

* Add `POSTING_FREEZE=` (commented, with a link to this file) to `.env.example` and a commented example to the
  deployment manifests / compose for **both** API and worker services. (`.env.example` was deliberately not edited.)
* Add a procurement posting scope (or a service-layer guard) if Phase 0 requires stopping the procurement landed
  bridge / receipt/bill postings; today those are explicitly out of scope.
* If operators need live verification without probing a real write route, consider a read-only endpoint reporting the
  active freeze scopes (not added here; no contract change was made).
* Add the new scopes/routes to any runbook/on-call checklist and re-check `_SCOPE_RULES` whenever a posting route is
  added. An integration test that walks the runtime OpenAPI for posting suffixes and cross-checks the scope map would
  be a useful follow-up.
