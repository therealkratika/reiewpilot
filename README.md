# ReviewPilot

ReviewPilot is a monorepo for AI-assisted GitHub pull-request reviews. The
primary application is a React dashboard backed by a FastAPI service, OpenAI
for review analysis, Gemini for fix proposals, GitHub, Redis/RQ, and SQLAlchemy
persistence.

## Architecture

```text
apps/web/       React 19 + Vite dashboard
apps/agents/    FastAPI application, RQ worker, SQLAlchemy models/migrations,
                and pytest suite
apps/api/       Separate Express scaffold; not used by the main application
docker-compose.yml
render.yaml     API, worker, managed PostgreSQL, and Redis-compatible service
```

The web dashboard calls the FastAPI service. Users sign in through GitHub App
user authorization. The API keeps an opaque HttpOnly session cookie, stores
only a hash of the session identifier, and encrypts the GitHub access token at
rest. User-triggered GitHub operations use that user's credential and check
live repository permissions. Fix approval records are bound to an exact
proposal, repository, PR, head SHA, user, and expiry.

The API fetches GitHub pull request data and asks OpenAI to analyze the diff.
Gemini generates fix proposals after a review when requested.
Webhooks remain publicly accessible only through HMAC signature verification
and are enqueued as uniquely identified RQ jobs in Redis; a separate worker
reviews the pull request. SQLAlchemy stores repository and PR metadata,
job/review history, findings, fix proposals, and publication state. Alembic
migrations run when the FastAPI application starts. User-initiated review
publication, fix approval/publication, logout, and webhook-triggered review
publication are recorded in an indexed audit table without storing credentials
or source diffs.

Redis holds queued jobs, retry state, and short-lived worker leases. Review
and job records are stored in the database; they are not automatically
expired. The database does not store GitHub tokens or full pull request
diffs. See [the development audit](./docs/DEVELOPMENT_AUDIT.md) for known
limitations and highest-priority risks.

## Local setup

### Recommended: Docker Compose

1. Copy `.env.example` to `.env`.
2. Create a GitHub App with user authorization enabled. Grant only the
   repository permissions needed by the app: Pull requests read/write and
   Contents read/write only if you intend to publish fix commits. Set the
   callback URL to `http://localhost:8000/v1/auth/callback`.
3. Configure `GITHUB_APP_CLIENT_ID`, `GITHUB_APP_CLIENT_SECRET`, and
   `GITHUB_OAUTH_CALLBACK_URL`. Generate `SESSION_ENCRYPTION_KEY` with:

   ```bash
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```

4. For local HTTP development, keep `SESSION_COOKIE_SECURE=false` and
   `SESSION_COOKIE_SAMESITE=lax`. Use `true` and `none` only with HTTPS.
5. Set `OPENAI_API_KEY` for code reviews and `GEMINI_API_KEY` for fix
   proposals. Set `GITHUB_TOKEN` and `GITHUB_WEBHOOK_SECRET` for webhook
   processing. `GITHUB_TOKEN` is for webhook worker activity; user-triggered
   GitHub operations use each signed-in user's GitHub App token. Keep real
   credentials out of Git.
6. From the repository root, run:

   ```bash
   docker compose up --build
   ```

Compose starts PostgreSQL, Redis with append-only persistence, the FastAPI
service, its independent RQ worker, and the Vite development server. Open
<http://localhost:5173> for the dashboard and <http://localhost:8000/docs>
for the API. Compose persists database and Redis data in named volumes.
Its PostgreSQL password is for local development only; never reuse it in a
deployed environment.

Stop the services with `docker compose down`. This preserves named volumes.

### Run the backend and worker directly

Python 3.12 is the tested deployment runtime. Start Redis and PostgreSQL
locally (or start only those Compose services with
`docker compose up -d redis database`), then from `apps/agents`:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-lock.txt
```

Use the same `REDIS_URL` and `DATABASE_URL` for the API and worker. For a
local Redis started by Compose, set `REDIS_URL=redis://localhost:6379/0`.
For a fully native development setup, the database defaults to
`sqlite:///data/reviewpilot.sqlite3`. With Redis and the database available,
run the following in separate terminals from `apps/agents`:

```bash
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
python -m app.worker
```

The worker must run separately from the API for webhook jobs to be processed.
If Redis is unavailable or not configured, webhook requests fail with a
retryable `503`; jobs are not accepted into an in-memory fallback queue.

### Run the dashboard directly

In another terminal:

```bash
cd apps/web
npm ci
npm run dev
```

Set `VITE_API_URL` in `apps/web/.env` to the FastAPI origin if it is not
`http://localhost:8000`. `VITE_AGENTS_URL` remains a supported fallback.

The separate Express service under `apps/api` is a placeholder scaffold,
not part of the production review flow:

```bash
cd apps/api
npm ci
npm run dev
```

## Environment variables

The root `.env.example` is a safe template; it contains no credentials.
Compose passes the root `.env` to both the agents API and worker and overrides
the database and Redis URLs to use its services. Set production secrets in the
hosting provider's secret/environment settings, not in source control or
frontend variables.

| Variable | Used by | Purpose and default |
|---|---|---|
| `OPENAI_API_KEY` | FastAPI/worker | OpenAI API credential for PR review analysis. |
| `OPENAI_MODEL` | FastAPI/worker | OpenAI review model; defaults to `gpt-4.1-mini`. |
| `GEMINI_API_KEY` | FastAPI | Gemini API credential used for fix proposals. `GOOGLE_API_KEY` is accepted as a compatibility fallback for this feature. |
| `GEMINI_MODEL` | FastAPI | Optional Gemini fix-proposal model; defaults to `gemini-3.8-flash`. |
| `GITHUB_TOKEN` | FastAPI/worker | Server credential used by webhook worker activity. Restrict its repository scope and permissions. Interactive API requests use the authenticated user's GitHub App access token instead. |
| `GITHUB_APP_CLIENT_ID` | FastAPI | GitHub App OAuth client identifier. |
| `GITHUB_APP_CLIENT_SECRET` | FastAPI | GitHub App OAuth client secret. Server-only; never expose it to Vite. |
| `GITHUB_OAUTH_CALLBACK_URL` | FastAPI | Exact callback URL configured in the GitHub App, normally `https://<api-host>/v1/auth/callback`. |
| `APP_ENV` | FastAPI | Set to `production` in deployment; when `WEB_ORIGIN` is absent, production disables browser CORS rather than allowing localhost. |
| `SESSION_ENCRYPTION_KEY` | FastAPI | Fernet key used to encrypt GitHub access tokens at rest. Keep stable across restarts and back it up securely; changing it invalidates existing stored tokens. |
| `SESSION_COOKIE_SECURE` | FastAPI | Secure-cookie flag; set `true` in production and `false` only for local HTTP development. |
| `SESSION_COOKIE_SAMESITE` | FastAPI | Cookie SameSite policy. Use `none` with `secure=true` when dashboard and API are cross-site; local HTTP can use `lax`. |
| `API_RATE_LIMIT_PER_MINUTE` | FastAPI | Per-user fixed-window limit; defaults to `60`. Redis backs the counter when `REDIS_URL` is configured; otherwise a process-local development fallback is used. |
| `GITHUB_API_URL` | FastAPI/worker | GitHub API origin; defaults to `https://api.github.com`. |
| `GITHUB_WEBHOOK_SECRET` | FastAPI | Shared webhook HMAC secret. Required to accept GitHub webhooks. |
| `REDIS_URL` | FastAPI/worker | Redis connection for durable RQ jobs, retries, and worker leases. Required for webhook enqueueing and processing. |
| `DATABASE_URL` | FastAPI/worker | SQLAlchemy URL. Defaults to local SQLite at `data/reviewpilot.sqlite3`; use shared PostgreSQL for multi-process/production deployment. Legacy `postgres://` and `postgresql://` URLs are normalized to psycopg. |
| `DATABASE_PATH` | FastAPI/worker | SQLite file path used only when `DATABASE_URL` is unset; defaults to `data/reviewpilot.sqlite3`. |
| `WEB_ORIGIN` | FastAPI | Exact browser origin allowed by CORS and unsafe-request Origin checks. If configured, no additional localhost origin is allowed. |
| `PORT` | FastAPI | Listening port for direct module startup; defaults to `8000`. Hosting platforms may provide it automatically. |
| `VITE_API_URL` | Vite dashboard | FastAPI base URL embedded at frontend build time; defaults to `http://localhost:8000`. |
| `VITE_AGENTS_URL` | Vite dashboard | Legacy fallback for `VITE_API_URL`; Compose uses this name. |
| `API_PORT` | Express scaffold only | Express scaffold port; defaults to `4000`. It does not configure FastAPI or Compose. |

Never put `OPENAI_API_KEY`, `GITHUB_TOKEN`, `GEMINI_API_KEY`, or
`GITHUB_WEBHOOK_SECRET` in `VITE_*` variables: frontend variables are bundled
into browser-visible code.

## GitHub webhook configuration

1. Set a high-entropy `GITHUB_WEBHOOK_SECRET` for the backend.
2. In the GitHub repository webhook settings, use
   `https://<backend-host>/v1/github/webhooks` as the payload URL, choose
   **application/json**, and subscribe to **Pull requests**.
3. Store the same secret in GitHub's webhook configuration; never put the
   value in this README or commit it.

The API validates `X-Hub-Signature-256` against the raw request body and
accepts `opened`, `reopened`, and `synchronize` actions. It queues a review
job and responds with a job ID. Jobs can be inspected at
`GET /v1/github/jobs/{job_id}`. RQ retries failed jobs up to three times with
scheduled delays of 15, 60, and 180 seconds; the worker runs with its
scheduler enabled. RQ retains successful jobs for 30 days and failed jobs
for 90 days. Database deduplication by repository, PR number, and head SHA
has no automatic expiry, so repeat deliveries for a completed head remain
deduplicated permanently.

The worker checks the PR head and its token-fenced Redis lease before
publishing. When valid findings exist, webhook processing may publish a
comment-only review. It does not create fix commits. Review publication
markers prevent duplicate comments after retries where GitHub accepted a
review but the worker did not receive confirmation.

## GitHub login and authorization

Configure a GitHub App with user authorization and use the exact API callback
URL in both the App and `GITHUB_OAUTH_CALLBACK_URL`. Configure its repository
permissions narrowly and install it on the repositories to be used. The
browser is redirected to GitHub by
`GET /v1/auth/login`; the API validates a one-time OAuth state at
`GET /v1/auth/callback`, then sets an HttpOnly session cookie and a CSRF cookie.
The GitHub token is encrypted in the database and never returned to the
browser. Sessions expire after seven hours; users must sign in again after
expiry. `POST /v1/auth/logout` revokes the server-side session. Historical
reviews created before login was introduced retain no user owner and are
therefore excluded from the user-scoped review-history endpoint.

All sensitive API routes require a valid session. Every repository operation
checks the user's current GitHub repository permissions; publication requires
write permission. Mutating browser requests must send the CSRF cookie value in
`X-CSRF-Token`. The frontend obtains that token from the authenticated
`GET /v1/auth/csrf` endpoint and keeps it in memory; the endpoint requires the
exact configured `Origin`, returns `Cache-Control: no-store`, and works when
the dashboard and API have different origins. CORS is restricted to the
configured `WEB_ORIGIN` and is not used as authentication. The API rate
limiter uses Redis in the deployed configuration.

To approve a proposed fix, the dashboard first asks the server to create an
approval record for the authenticated user and the current PR head SHA. The
subsequent publication request carries only the returned approval ID; the
server reloads the stored proposal, rechecks permission and PR SHA immediately
before commit creation, and consumes the approval once. Dry-run remains the
backend default. Use HTTPS and a stable, secret `SESSION_ENCRYPTION_KEY` in
production.

Publication status is stored against the exact fix proposal. A definite GitHub
rejection is marked `failed` and may be retried only through the explicit retry
endpoint after the server rechecks ownership, repository write permission, and
the original PR head and branch. A timeout or interrupted request is marked
`outcome_unknown`; reconcile it before any further action. Reconciliation only
checks GitHub for the intended commit and never creates commits. Unknown
outcomes cannot be retried automatically or through the manual retry endpoint.

## API endpoints

The interactive OpenAPI reference is available at `/docs`.

| Method and path | Behavior |
|---|---|
| `GET /health` | Basic API liveness check; does not verify Redis or GitHub connectivity. |
| `GET /v1/auth/login` | Start GitHub App OAuth login. |
| `GET /v1/auth/callback` | Validate OAuth state and establish a secure session. |
| `GET /v1/auth/me` | Return the authenticated user's public profile. |
| `GET /v1/auth/csrf` | Return the session-bound CSRF token to the configured browser origin; response is not cacheable. |
| `POST /v1/auth/logout` | Revoke the current session; requires CSRF token. |
| `POST /v1/github/webhooks` | Verify and enqueue supported GitHub pull-request events. |
| `GET /v1/github/jobs/{job_id}` | Read persisted and RQ queue status after repository authorization. |
| `GET /v1/github/pulls/{owner}/{repo}/{pull_number}` | Fetch pull-request metadata, diff, and changed files. |
| `POST /v1/github/pulls/{owner}/{repo}/{pull_number}/review-pipeline` | Analyze a pull request; optionally propose and validate a fix. |
| `POST /v1/reviews/analyze` | Analyze a supplied diff and validate finding locations. |
| `POST /v1/fixes/propose` | Generate a fix proposal from supplied source and findings. |
| `POST /v1/workflows/review-and-fix` | Analyze a diff and propose a structurally scoped fix. |
| `POST /v1/workflows/review-fix-validate` | Run the review/fix workflow and optional Docker-based JavaScript validation. |
| `POST /v1/validation/run` | Validate supplied JavaScript files in a constrained Docker container. |
| `POST /v1/github/reviews/publish` | Publish an explicitly supplied review; dry-run defaults to `true`. |
| `POST /v1/github/fixes/{fix_proposal_id}/approve` | Create a server-side approval bound to a proposal and the current PR head. |
| `POST /v1/github/fixes/publish` | Publish the stored proposal using a server-issued `approval_id`; dry-run defaults to `true`. |
| `GET /v1/github/fixes/{fix_proposal_id}/status` | Read the authenticated user's persisted publication status and retry eligibility. |
| `POST /v1/github/fixes/{fix_proposal_id}/reconcile` | Check GitHub for a commit after an uncertain publication; does not create commits. |
| `POST /v1/github/fixes/{fix_proposal_id}/retry` | Explicitly retry a definitely failed publication after server-side eligibility checks. |
| `GET /v1/reviews/history` | Return only the authenticated user's manual review history. |

`/v1/github/webhooks` is the only public operational API route; it requires the
existing HMAC signature. AI, repository, validation, history, job, and
publication routes require an authenticated session. Webhook job status is
visible only to users with current access to that repository.

The Docker validator requires a working Docker daemon and supports JavaScript
syntax plus recognized Node test files. The native Render API service does
not provide a Docker daemon; validation there requires a separate isolated
worker/service.

## Testing and dependency pinning

Run the backend tests from the repository root or `apps/agents`:

```bash
python -m pytest -q
```

For a manual schema upgrade from `apps/agents`, run:

```bash
alembic upgrade head
```

The API also applies pending Alembic migrations during startup.

Run frontend API tests and a production build from `apps/web`:

```bash
npm ci
npm test
npm run build
```

The frontend test command runs the existing Node API/status tests followed by
rendered Dashboard tests with Vitest, jsdom, and React Testing Library. Dashboard
tests mock API responses and do not call GitHub or AI providers.

The Express scaffold can be typechecked separately from `apps/api` with
`npm ci && npm run typecheck`; it is not used by the main dashboard flow.
There is currently no configured lint command.

`apps/agents/requirements.txt` declares supported version ranges;
`requirements-lock.txt` pins the Python 3.12 deployment/test environment.
CI, the backend Docker image, and Render install from the lockfile. The web
and Express projects use their committed `package-lock.json` files with
`npm ci`. GitHub Actions runs backend tests, frontend tests/build, and the
Express scaffold typecheck plus high-severity npm dependency audits for
pushes and pull requests targeting `main`.

## Docker and Render deployment

The backend [Dockerfile](./apps/agents/Dockerfile) builds the API/worker
image using the pinned Python lockfile and includes Alembic migrations.
Docker Compose additionally starts a Node 22 development container for the
dashboard and local PostgreSQL/Redis services. There is no production
frontend container image; deploy the static Vite build separately if needed,
setting `VITE_API_URL` at build time.

The [Render Blueprint](./render.yaml) provisions the FastAPI web service, a
separate RQ worker, managed PostgreSQL, and a Redis-compatible Key Value
service. It does not provision the frontend. To deploy:

1. Create the Render services from the Blueprint.
2. Add `OPENAI_API_KEY`, `GEMINI_API_KEY`, `GITHUB_TOKEN`, and
   `GITHUB_WEBHOOK_SECRET` as private environment values for both API and
   worker. Set `OPENAI_MODEL` to `gpt-4.1-mini` unless you need another
   supported OpenAI model.
3. Set `GITHUB_APP_CLIENT_ID`, `GITHUB_APP_CLIENT_SECRET`,
   `GITHUB_OAUTH_CALLBACK_URL`, and a stable generated
   `SESSION_ENCRYPTION_KEY` as private values on the API service. Set
   `WEB_ORIGIN` to the exact deployed dashboard origin; configure Secure
   cookies and `SameSite=None` when needed for cross-site hosting.
4. If deploying the dashboard, build `apps/web` using `npm ci && npm run
   build` and set `VITE_API_URL` to the public API origin.
5. Configure the GitHub App callback and webhook URL/secret, then verify `/health` and
   inspect a webhook job through its status endpoint.

The API and worker must share the same PostgreSQL and Redis URLs. Alembic
migrations run on API startup. Back up PostgreSQL and use backward-compatible
migrations. Confirm the selected Redis service's persistence and recovery
guarantees meet queue durability needs. The Render API health check is
liveness-only; it does not signal queue/database readiness.

Remaining limitations: GitHub user access tokens are not refreshed; users
must sign in again after the seven-hour session expires. The local rate-limit
fallback is process-local and is intended only for development. Existing
webhook worker operations still use the separately configured
`GITHUB_TOKEN`; keep that credential narrowly scoped and do not reuse the
local Compose database password.
