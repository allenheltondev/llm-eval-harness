# Serverless deployment — shared contract

The harness has two ways to run, and the second is strictly additive:

- **Local-first (unchanged, the default)**: `make dev` — uvicorn + vite on your
  machine, SQLite history, evals in either lane. Nothing here changes.
- **Deployed (this document)**: everything on AWS is serverless. Lambda for the
  server, S3 + CloudFront for the SPA, DynamoDB for state, and a second Lambda
  for evaluation execution. **No long-lived containers anywhere**, and no
  exceptions to that.

This is the contract between the server-side work (history backend, lane
gating) and the infra work (Lambda hosting, packaging, CDN). Names here are
normative.

The infra half is built. See
[`serverless-deploy-infra.md`](./serverless-deploy-infra.md) for how it is
packaged and wired, with citations and the list of things only a real deploy
can prove — including two places where the implementation deliberately
diverges from the sketch below: CORS is the empty list rather than the
CloudFront domain (same-origin needs none, and deriving it would be circular),
and SPA fallback is a per-behaviour CloudFront Function rather than
distribution-wide `CustomErrorResponses` (which would corrupt the API's own
403/404s).

## Compute shape

| Piece | Deployed as |
|---|---|
| FastAPI server | One Lambda function (zip, arm64, Python 3.12) running the UNCHANGED
  `nimbus.main:app` behind the **AWS Lambda Web Adapter** layer, exposed via a
  **Function URL with `InvokeMode: RESPONSE_STREAM`** so `POST /runs` and the
  evaluation event streams keep their NDJSON semantics. `AWS_LWA_INVOKE_MODE=response_stream`. |
| React SPA | Static build in S3 behind CloudFront. `VITE_API_URL` baked at build
  time pointing at the server's URL. |
| Eval execution | A worker Lambda, invoked asynchronously (`docs/cloud-evals-infra.md`). |
| History | DynamoDB (below). SQLite never runs in Lambda. |

Timeout: server Lambda 900s (a streaming run must finish inside one invocation).
Memory 1024MB default, parameterized.

## History backend

`NIMBUS_HISTORY_BACKEND: "sqlite" | "dynamodb" | "auto"` (default `auto`:
dynamodb when running inside Lambda — detect via `AWS_LAMBDA_FUNCTION_NAME` —
else sqlite).

The DynamoDB backend implements the SAME repository surface as
`nimbus/store/history.py` (create_run/update_run/get_run/delete_run/
list_runs/iter_runs_export/create_evaluation/update_evaluation/get_evaluation/
list_evaluations, identical signatures and cursor semantics) against the
stack's `EvalTable`, REUSING the cloud-eval item shapes verbatim
(docs/cloud-evals.md): `RUN#{id}/META` with `GSI1PK="RUN", GSI1SK={ts}`,
`EVAL#{id}/META` with `GSI1PK="EVAL"`. One deliberate consequence: deployed-server
runs and cloud-lane worker runs land in the same partitions and read back
through one code path. Filters (model_id/status/since) apply
post-page like the existing cloud listing. TTL: history is kept for
`HistoryRetentionDays` (default `0`, forever) — see docs/cloud-evals.md.

Evaluations in the deployed server are cloud-lane only:
- `POST /evaluations` with `execution: "local"` → 400
  `{"error": {"code": "local_lane_unavailable", ...}}` when the local lane is off.
- Local lane availability is a setting: `NIMBUS_LOCAL_EVALS: bool` default
  `auto` semantics — disabled when running in Lambda, enabled otherwise.
- Health gains `"local_evals": {"available": bool}`; the UI's "This machine"
  option disables (with hint) when false, and the default flips to cloud.

## Auth (deployed)

The deployed server requires sign-in; the gate is the application, not the
infrastructure. The Function URL keeps `AuthType: NONE` and CloudFront stays
open (neither can be closed for a browser that POSTs — CloudFront OAC for
function URLs needs a viewer-computed body hash; `serverless-deploy-infra.md`
"Auth"). CloudFront fronts BOTH the SPA (S3 origin) and the server (Function
URL origin, path `/api/*`) so the browser sees one origin — no CORS in
production, and `VITE_API_URL` stays relative.

Sign-in is the Ready, Set, Cloud shared pool that `readysetcloud/rsc-core`
owns (the browser calling `cognito-idp` directly, no Hosted UI); each app
brings its own client:

- **Template** (`infra/template.yaml`, condition `DeployServer`): parameter
  `AuthUserPoolId` resolves the shared pool from SSM
  (`/readysetcloud/auth/user-pool-id`, so the stack deploys in the account
  and region rsc-core does). On it the stack creates `AuthClient`
  (`${AWS::StackName}-app`, `USER_PASSWORD_AUTH` + `REFRESH_TOKEN_AUTH`, no
  secret, 1h id/access tokens, 30-day refresh) and `AccessGroup` (parameter
  `AccessGroupName`, `make deploy-backend ACCESS_GROUP_NAME=...`; empty by
  default, which names the group after the stack -- group names are shared
  by every stack on the pool, stack names are unique per account and region). Outputs `UserPoolId`,
  `UserPoolClientId`, `AccessGroupName`. The server function gets
  `NIMBUS_AUTH_USER_POOL_ID` / `NIMBUS_AUTH_CLIENT_ID` /
  `NIMBUS_AUTH_REQUIRED_GROUP`. The stack's earlier own pool
  (`UserPool` / `UserPoolClient`, output `LegacyUserPoolId`) is unused and
  `DeletionPolicy: Retain`, so its accounts survive; it can be removed once
  everyone has an RSC account.
- **Deploy order**: pointing a server whose code ignored the group at a
  pool anyone can sign up to would open it for as long as CloudFormation
  takes between the configuration and the code update. So
  `scripts/check-deploy-prerequisites.sh` reads the live `/health` first and
  refuses the deploy unless it says `supports_required_group: true`.
- **Server** (`nimbus/auth.py`): with both settings present, every router
  except `/health` carries a `require_auth` dependency. It accepts
  `Authorization: Bearer <jwt>` where the JWT is an ID token (`aud` = client)
  or an access token (`client_id` = client), RS256-signed by the pool's JWKS
  (fetched once per process, re-fetched on an unknown `kid`), with `iss`,
  `exp` and `token_use` checked. Failure is `401 {"error": {"code":
  "unauthorized"}}`; an unreachable JWKS is `502 upstream_error`. Neither
  setting present (every local run, the E2E suite) means no gate.
- **Authorization** (optional): `NIMBUS_AUTH_REQUIRED_GROUP` names a Cognito
  group a token must carry in `cognito:groups`; a valid token without it is
  `403 {"error": {"code": "forbidden", "detail": {"required_group": ...}}}`.
  This is what makes a pool that other apps share -- and that anyone can sign
  up to -- safe: an account proves who someone is; the group grants them
  this stack.
- **Health**: `GET /health` stays open and publishes
  `"auth": {"required": false, "supports_required_group": true}` or
  `{"required": true, "provider": "cognito", "region", "user_pool_id",
  "client_id", "required_group", "supports_required_group": true}` — the
  SPA's only source of auth configuration, so nothing is baked in at build
  time. `supports_required_group` says the running server enforces a group,
  which a deploy that moves the stack to a shared pool checks first.
- **SPA** (`app/src/auth/`): sign-in is the Ready, Set, Cloud package,
  `@readysetcloud/ui/auth` (its `LoginForm` with the new-password,
  confirmation, reset and -- on a group-gated pool -- sign-up flows; silent
  refresh; revoke on sign-out; the `rsc:auth` session). `AuthGate` reads
  `/health`; when auth is required it configures the package, installs its
  token provider on the HTTP layer (`setAuthTokenProvider`, so every JSON
  request and NDJSON stream carries the bearer header) and renders the
  sign-in flows until a session exists. A `401` from the API drops the
  session and returns to sign-in with a notice; a `403` shows a no-access
  screen naming the account and the group to ask for.
- **Users**: anyone can create an RSC account; `make grant-access EMAIL=...`
  (`admin-add-user-to-group` with the stack's `UserPoolId` and
  `AccessGroupName` outputs) is what lets them in, `make revoke-access`
  undoes it. `make create-user EMAIL=...` invites someone with no account
  (Cognito emails a temporary password) and grants them in one step.

## Per-user spend

Every request that carries a verified identity is counted against its user: one
counter per `(user, UTC day or month)`, on the stack's table (`SPEND#<sub>` items, no GSI1
keys, expired by the table's TTL after 90 days). Evaluations and direct runs both count, and a
cloud evaluation settles from the worker into the same counter the server reserved from.
Spend is estimated from the built-in price table; a stack that never sets a limit still gets
the counters, which is how a bill is attributed.

`SPEND_LIMIT_USD=25 SPEND_WINDOW=day make deploy-backend` (the `SpendLimitUsd` and `SpendWindow`
parameters) caps each user. Over it, `POST /evaluations` and `POST /runs` answer `402
spend_limit_reached`, with `limit_usd`, `spent_usd`, `estimate_usd` and `window` in `detail`.
A limited stack also refuses a model with no price (`400 spend_model_unpriced`): its spend
could not be counted.

- **Reserve, then settle.** Starting work adds its estimate to the counter first and looks second,
  so two requests racing for the last dollars cannot both pass; ending it swaps the estimate for the
  real cost, in the window it started in. A cancelled or failed run gives back what it did not spend.
  A worker that dies mid-evaluation leaves its reservation until the counter expires, which
  errs toward refusing, never toward overspending.
- **Identity is the token's.** The server overwrites any `principal` a request body carries. Runs
  and evaluations on a stack with no auth (local use) are not counted.
- **Where it shows.** An evaluation's stored `config` carries `user` (and `user_email`, when the
  token has one). A run's carries `user`, whether it was started alone or by an evaluation. That
  is also who may [compare it](attempt-comparison.md#who-may-compare-what) with another.

## Deploy flow

- `make deploy` = `make deploy-backend` (package the server zip and the eval
  worker zip — uv, arm64 wheels, manylinux_2_28 — upload both, deploy the SAM
  stack: table + worker runtime + server function + LWA layer + Function URL +
  S3 bucket + CloudFront + Cognito) then `make deploy-frontend` (build the SPA
  with `VITE_API_URL=/`, sync to S3, invalidate). Idempotent; prints the final
  URL. CI runs the same two targets as separate jobs.
- Stack outputs added: `ServerFunctionUrl`, `AppUrl` (the custom domain when
  there is one, the CloudFront domain otherwise), `AppBucket`.
- **Custom domain** (production only): parameters `AppDomainName` and
  `AppHostedZoneId`, both empty by default; condition `DeployCustomDomain`
  needs both. With them the stack creates `AppCertificate` (ACM, DNS
  validation -- CloudFormation writes the validation record in the zone and
  waits for issuance; CloudFront needs it in us-east-1, where this stack is),
  sets the distribution's `Aliases` and `ViewerCertificate` (SNI,
  TLSv1.2_2021), and adds `AppDnsRecord` / `AppDnsRecordIpv6` (A/AAAA aliases
  to the distribution). The same shape as `readysetcloud/newsletter-service`'s
  frontend domain. `.github/workflows/deploy.yaml` passes
  `nimbus.readysetcloud.io` and the Production environment's `HOSTED_ZONE_ID`
  variable, and fails rather than deploys when the variable is missing (an
  omitted parameter keeps its previous value under `sam deploy`, so skipping
  it would silently change nothing). Removing a domain takes explicit empty
  values: `make deploy-backend APP_DOMAIN_NAME= APP_HOSTED_ZONE_ID=`.
  `pull-request.yaml` (staging) passes neither. The CloudFront domain keeps
  working alongside the custom one.
- IAM for the server function role: Bedrock invoke + guardrails, DynamoDB on the
  table, `lambda:InvokeFunction` on the worker function. The
  template injects NIMBUS_EVAL_TABLE / EVAL_FUNCTION_NAME / AUTH_* directly
  from `!Ref`/`!GetAtt`; there is no runtime discovery of anything.

### The rename to Nimbus

CloudFormation applies a function's configuration and its code in separate
calls, and requests are served in between, so no single deploy may change
something the code on the other side of that gap still needs. The rename from
`evalharness` to `nimbus` was therefore spread over three releases:

1. every application setting was given under both names, `NIMBUS_*` and
   `EVALHARNESS_*` with the same value, so old code never lost its settings —
   above all the auth pair, without which it would have served every route
   unauthenticated through the public Function URL — and the worker's `Handler`
   kept its old name, served by a shim in the worker zip;
2. the `EVALHARNESS_*` variables were dropped and the `Handler` moved to
   `nimbus.worker.lambda_app.handler`, with the shim still shipped in case the
   new code landed before the new handler;
3. the shim was deleted. That release is only safe once step 2 has
   *succeeded* on the stack, so `make deploy-backend` now first runs
   `scripts/check-deploy-prerequisites.sh`, which reads the live worker's
   `Handler` and stops the deploy unless it is already
   `nimbus.worker.lambda_app.handler`. The workflow's concurrency group orders
   deploys but would still run this one after a failed step 2. The check fails
   closed: it needs `cloudformation:DescribeStackResource` and
   `lambda:GetFunctionConfiguration`, and a denial stops the deploy with the
   reason.

The same pattern applies to any future rename of a setting or a handler: add
the new name alongside the old, switch over, then remove the old — one deploy
each. The CLI and a local server still read `EVALHARNESS_*` as a fallback on
people's own machines; that is unrelated to the deployed stack.

## Out of scope (documented, not built)

Custom domains, WAF, self sign-up / per-user data isolation (the pool gates
access; the data behind it is still one shared workspace), provider API keys
for non-Bedrock models in the deployed server (same Bedrock-only caveat as
the worker; add SSM-parameter wiring later if wanted).
