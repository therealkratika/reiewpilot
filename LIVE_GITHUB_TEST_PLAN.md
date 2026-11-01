# ReviewPilot Live GitHub Integration Test Plan

This plan is for an operator to run against a disposable repository and test
pull request. Do not use a production repository or production credentials.
The audit that produced this plan made no external provider requests and
created no GitHub resources.

## Readiness summary

The current implementation supports GitHub App user OAuth, authenticated
repository operations, signed pull-request webhooks, Redis/RQ background
reviews using OpenAI, Gemini fix proposals, persisted proposal publication
status, explicit approval, read-only reconciliation, and explicit retries for
definite failures.

**Important blocker for validating code in the standard deployment:** the
Docker-based JavaScript validator needs the Docker CLI and a reachable Docker
daemon. The FastAPI Docker image does not install the Docker CLI, Docker
Compose does not expose a Docker socket to the API container, and the Render
API service is native Python. In those environments validation should be
expected to return `unavailable`; do not solve this by mounting the host
Docker socket into the API container. A separate isolated validation worker
or a carefully controlled developer-host setup is needed to test a passing
validation run.

Webhook-triggered reviews may publish **review comments** on the PR using
`GITHUB_TOKEN`; they do not create fix commits. Fix commits are created only
through the authenticated dashboard approval/publish flow (or an explicit
eligible retry).

## Prerequisites

- A disposable GitHub repository owned by a test account or organization.
- A disposable test PR containing a small, clear JavaScript issue and a
  changed JavaScript file. A clear null/undefined guard issue improves the
  chance OpenAI returns a relevant finding, but generated findings and
  proposals are not deterministic.
- A GitHub App with user authorization enabled and access installed/granted
  for the disposable repository.
- A narrowly scoped server-side GitHub token for webhook worker activity.
  Limit it to the disposable repository. The worker uses this credential to
  read PR data and publish comment-only PR reviews.
- An OpenAI API key approved for sending the test PR diff to OpenAI. A Gemini
  API key is also needed if testing fix proposals, which send the selected
  source file and finding context to Gemini. Confirm that this is permitted
  under the repository's data-handling rules.
- Local Docker Engine/Desktop, Docker Compose, Python 3.12, Node.js/npm, and
  the repository's installed dependencies for the local Compose test.
- An HTTPS-reachable webhook URL for GitHub. GitHub cannot deliver to
  `localhost`; use an approved temporary HTTPS tunnel to the local API if
  testing locally. Keep the tunnel active only for the test and do not expose
  any other development service through it.

## Configuration

Copy the safe template to the ignored local `.env` file and fill it locally.
Do not paste credential values into this document, source control, frontend
variables, issue trackers, or logs. `.env.example` contains empty secret
values. The repository `.gitignore` excludes `.env`; verify the file remains
untracked before any commit.

### Required secrets

| Variable | Use in this test |
|---|---|
| `GITHUB_APP_CLIENT_SECRET` | Server-side GitHub App OAuth code exchange. |
| `SESSION_ENCRYPTION_KEY` | Fernet encryption for OAuth access tokens stored in the database. Generate a fresh key for this local test and keep it stable while the test database is in use. |
| `GITHUB_WEBHOOK_SECRET` | HMAC-SHA256 verification for webhook deliveries. Use the same high-entropy value in the repository webhook configuration and backend. |
| `GITHUB_TOKEN` | Server-side token used by webhook worker GitHub operations. Restrict its repository scope and permissions to the disposable repository. Interactive dashboard operations use the signed-in user's token instead. |
| `OPENAI_API_KEY` | OpenAI API key for review analysis. |
| `GEMINI_API_KEY` | Gemini API key for fix proposal generation. |

`GITHUB_APP_CLIENT_ID` is required configuration but is an identifier, not a
secret. `GOOGLE_API_KEY` is a code-supported compatibility fallback for
`GEMINI_API_KEY`; the template documents `GEMINI_API_KEY`, so prefer that.

### GitHub App and webhook settings

1. Enable user authorization for the GitHub App.
2. Set its callback URL to the exact value of `GITHUB_OAUTH_CALLBACK_URL`.
   For local development the template uses
   `http://localhost:8000/v1/auth/callback`. For an HTTPS deployment use the
   exact HTTPS API URL and keep it identical in the App and backend config.
3. Grant only the repository permissions needed for this test:
   - **Metadata:** read-only (GitHub's required repository metadata access).
   - **Pull requests:** read and write, for PR reads and review operations.
   - **Contents:** read and write for interactive fix commit publication.
4. Install the App or grant it access to the disposable repository. The
   authenticated test user must also have repository read access for review
   and write access for approval/publication.
5. In the disposable repository's **Settings → Webhooks**, configure:
   - Payload URL: `https://<temporary-host>/v1/github/webhooks`
   - Content type: `application/json`
   - Secret: the same value configured as `GITHUB_WEBHOOK_SECRET`
   - Event subscription: **Pull requests**
6. GitHub may send multiple pull-request actions, but ReviewPilot only queues
   `opened`, `reopened`, and `synchronize`. A Ping or an unrelated action is
   acknowledged as ignored and is not an end-to-end review test.

### Database, queue, and application variables

| Variable | Requirement and behavior |
|---|---|
| `DATABASE_URL` | Shared database URL for API and worker. SQLite is the local fallback; use PostgreSQL for the Compose integration test and any multi-process deployment. Alembic migrations run when the API starts. |
| `REDIS_URL` | Shared Redis URL for API and worker. Required for durable webhook enqueueing, RQ processing, leases, and configured rate limiting. Queue access failures return a retryable service error; there is no in-memory queue fallback. |
| `WEB_ORIGIN` | Exact browser origin, without a path; local Compose uses `http://localhost:5173`. It is used by CORS and unsafe-request Origin checks. In production it must be set; production does not fall back to localhost. |
| `APP_ENV` | Keep `development` for this local test. Production behavior requires explicit origins and secure cookie settings. |
| `SESSION_COOKIE_SECURE` | Set `false` only for local HTTP. Set `true` for HTTPS. |
| `SESSION_COOKIE_SAMESITE` | `lax` is appropriate for the local same-site setup. Cross-site dashboard/API hosting requires `none` together with `SESSION_COOKIE_SECURE=true`. |
| `API_RATE_LIMIT_PER_MINUTE` | Optional override; defaults to 60. With `REDIS_URL` configured, rate-limit Redis failures fail closed with HTTP 503. |
| `GITHUB_API_URL` | Optional; defaults to `https://api.github.com`. Do not point it at a production-like proxy or alternate host for this test. |
| `PORT` | Used for direct FastAPI startup/hosting when the launcher consumes it. Render supplies this. Docker Compose starts FastAPI on port 8000 explicitly. |
| `DATABASE_PATH` | SQLite fallback only when `DATABASE_URL` is unset. |

The template's `API_PORT` belongs to the separate Express scaffold; it does
not configure the FastAPI application. The Compose web service sets
`VITE_AGENTS_URL=http://localhost:8000`. For a separately run frontend,
`VITE_API_URL` selects the API URL and `VITE_AGENTS_URL` is its legacy
fallback. Both are browser-visible build/runtime configuration: never put
secrets in either variable.

The template sets `OPENAI_MODEL=gpt-4.1-mini` for review analysis and
`GEMINI_MODEL=gemini-2.5-flash` for fix proposals. The fixer defaults to
`gemini-3.8-flash` if `GEMINI_MODEL` is unset. Use models available to the
configured provider accounts and compatible with their structured response
schemas.

### Local startup

1. Ensure local credentials are set in `.env`, without displaying or copying
   them elsewhere. For example, generate a session encryption key locally:

   ```bash
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```

2. Start the local stack:

   ```bash
   docker compose up --build
   ```

3. Open the dashboard at <http://localhost:5173>, API docs at
   <http://localhost:8000/docs>, and health endpoint at
   <http://localhost:8000/health>. `/health` is a liveness check only; it
   does not verify database, Redis, GitHub, or AI provider readiness.
4. The API applies pending Alembic migrations at startup. Verify the API and
   worker use the same PostgreSQL and Redis services. Compose overrides
   `DATABASE_URL` and `REDIS_URL` inside those containers.
5. If testing validation, first check whether the validator can run in the
   API execution environment. The standard API container is not Docker
   enabled; a native host API needs a reachable database/Redis and host Docker
   daemon. Do not expose the host Docker socket to the API container.

## Manual end-to-end cases

Record only non-secret identifiers such as PR number, webhook job ID, and
proposal ID. Do not record OAuth cookies, CSRF values, tokens, full diffs, or
source files in test notes.

### 1. GitHub OAuth login and session

1. Open the dashboard and select **Continue with GitHub**.
2. Authorize the configured GitHub App as the test user.
3. Confirm the browser returns to the configured dashboard origin and shows
   the signed-in profile.
4. Confirm `GET /v1/auth/me` returns the test user's public profile and
   `GET /v1/auth/csrf` succeeds for the configured `WEB_ORIGIN`.
5. Confirm the browser stores the session cookie as HttpOnly and the CSRF
   cookie as readable by the frontend. Do not copy cookie values.

**Expected:** OAuth state is accepted once, the seven-hour server session is
created, and GitHub credentials are not returned to frontend code. A second
use of an expired/replayed OAuth state should fail.

**If it fails:** verify client ID/secret, callback exact match, app user
authorization setting, session encryption key, callback URL reachability,
browser origin, cookie Secure/SameSite settings, and API logs. A missing or
invalid encryption key prevents authentication setup.

### 2. Webhook delivery, signature, queue, and worker

1. Confirm the temporary HTTPS URL reaches the local API at
   `/v1/github/webhooks`.
2. Trigger a real `opened`, `reopened`, or `synchronize` event on the
   disposable PR after webhook configuration. Do not use a Ping as the
   functional event. A new PR head is required to exercise a new job because
   completed repository/PR/head jobs are deduplicated without expiry.
3. In GitHub **Settings → Webhooks → Recent Deliveries**, inspect the
   delivery. Confirm HTTP 202 and a response containing a job ID and
   `accepted` (or `duplicate` if this head was already queued/processed).
4. Inspect the job with the authenticated endpoint:
   `GET /v1/github/jobs/{job_id}`. Confirm it advances from queued/started to
   completed, or note retrying/failed and its sanitized status.
5. Watch API and worker logs as described below.

**Expected:** the webhook is accepted only with a valid `X-Hub-Signature-256`
for the exact raw body. A bad signature returns 401 and queues nothing.
Relevant events are stored and enqueued in Redis-backed RQ. The worker checks
the current PR head and a Redis lease, runs review analysis, persists the
result, and may publish a comment-only GitHub review when valid findings are
returned. It does not create a fix commit. Repeated deliveries for the same
repository/PR/head are deduplicated.

**If it fails:** verify the tunnel URL, webhook event subscription, secret
match, API availability, `REDIS_URL`, `GITHUB_TOKEN` scope, worker process,
repository access, and job status. A 503 from the webhook endpoint indicates
the job service could not persist/enqueue the event; GitHub can retry the
delivery. Do not repeatedly redeliver an already completed head expecting a
new job; create a new test head through normal test-repository work instead.

### 3. OpenAI review and Gemini fix proposal persistence

1. In the dashboard, enter the disposable repository owner/name and PR number.
2. Select **Generate fix proposal**, enter the path of a file changed in the
   PR, and leave validation unchecked for the first pass if Docker validation
   is unavailable.
3. Run **Review Pull Request**. This is an authenticated user operation and
   uses the test user's GitHub access token after checking repository read
   permission.
4. Confirm the review findings, proposed patch, explanation, assumptions, and
   tests-to-add are displayed. Record the numeric proposal ID.
5. Confirm the status endpoint
   `GET /v1/github/fixes/{proposal_id}/status` returns the persisted initial
   status, normally `pending`.

**Expected:** the pipeline fetches the PR snapshot, diff, and files; OpenAI
returns structured findings; findings are checked against added lines. A
proposal is generated only when there is an accepted finding for the selected
changed file and the patch passes single-file structural scope validation.
Review history and the exact fix proposal ID are persisted. Webhook worker
reviews do not request fix proposals; use this Dashboard operation for the
proposal test.

**If it fails:** confirm the PR is open and the file is in its changed-files
list, the test user has repository access, `OPENAI_API_KEY` is valid and
quota is available, and the configured model supports the structured schema.
If testing fix proposals, also check `GEMINI_API_KEY`. Either model may return
no applicable finding or no proposal; that is not proof of a persistence
failure. Check API logs and the safe error shown by the dashboard.

### 4. Optional isolated JavaScript validation

1. Use a disposable JavaScript target/test file only. Select the validation
   option when requesting a proposal.
2. For a passing run, the API process must have the Docker CLI and a reachable
   Docker daemon, and the `node:22-alpine` image must be available. The
   validator disables container networking, applies memory/CPU/process
   limits, mounts the temporary workspace read-only, and destroys it after
   completion.
3. Confirm the Dashboard reports `passed`, `failed`, or `unavailable`
   accurately. Validation does not apply the proposed code to GitHub and does
   not prove the fix is correct.

**Expected in the standard Compose API container or Render:** validation can
be `unavailable` because the API image does not include Docker CLI/daemon
access. This is a known deployment limitation, not a reason to mount a host
Docker socket. A successful live validation test requires a separately
designed isolated executor or a deliberately configured local environment.

### 5. Authorization, approval, stale head, and CSRF

1. Before publication, use a second test user without write access to the
   disposable repository. Confirm approval is denied. Confirm a different
   user cannot publish an approval created for the first user.
2. As the authorized owner of the proposal, inspect the complete patch and
   assumptions. Confirm the dashboard asks for explicit confirmation before
   it requests approval/publication.
3. In browser developer tools, verify mutating requests carry the
   session-bound `X-CSRF-Token` and credentials are included. Never copy the
   token into notes.
4. For a stale-head check, do not continue toward publication with an old
   proposal. If the branch changes before approval, expect approval to be
   rejected with a conflict; generate a new review/proposal for the new head.

**Expected:** approval is tied to the exact proposal, approving user,
repository, PR, and head SHA and expires after 15 minutes. Publishing reloads the approval,
checks ownership/expiry and current write permission, checks the PR head and
branch again immediately before commit creation, consumes the approval
atomically, and uses GitHub GraphQL `expectedHeadOid` as a final concurrency
check. Mutations with missing/incorrect CSRF or a mismatched configured Origin
are rejected.

**If it fails:** distinguish expired session (401), CSRF/origin rejection
(403), lack of repository permission (403), and stale head (409). Confirm the
API `WEB_ORIGIN` exactly matches the browser origin and the API URL selected
by the frontend.

### 6. Explicit publication and persisted success

1. Only after inspecting the patch and deciding to publish, click
   **Approve & publish fix** in the disposable PR dashboard.
2. Confirm the browser's explicit confirmation prompt. Do not issue a raw
   publication request or set `dry_run=false` from a script.
3. Confirm the proposal transitions through `publishing` to `published`.
4. Confirm the Dashboard shows a GitHub commit link only after the backend
   confirms publication and returns a commit URL.
5. Open that link and verify the commit is on the expected PR branch, changes
   only the intended file, and includes the `ReviewPilot-Proposal-ID` commit
   marker.
6. Confirm the proposal status endpoint exposes the same commit SHA/URL.

**Expected:** exactly one commit is made against the approved head. GitHub
mutation errors are persisted as `failed` only when treated as definite;
network ambiguity is recorded as `outcome_unknown`. The UI must not display
success until the backend returns confirmed publication status.

**If it fails:** inspect the HTTP status and API log. A stale head/branch or
GitHub `expectedHeadOid` conflict should not be retried against a changed
head. Check the proposal status endpoint before taking any further action.

### 7. Reconciliation and retry safety

These are safety checks, not permission to repeat a commit operation.

1. Do not deliberately disconnect the network, kill the API, or interrupt a
   GitHub commit request to manufacture a timeout. GitHub may have accepted
   such a request, so repeating it can create an unwanted commit.
2. If a genuine attempt reaches `outcome_unknown`, use **Reconcile
   publication** only. Confirm it sends the reconciliation endpoint and
   does not submit a GitHub commit mutation.
3. If reconciliation finds the intended commit, expect status `published`
   and the confirmed SHA/URL. If it cannot prove the result or GitHub is
   unavailable, expect `outcome_unknown` to remain and retry to stay hidden
   or blocked.
4. Retry is available only if the backend reports `failed` and
   `retry_eligible=true`. A published, publishing, or unknown proposal must
   not show an enabled retry control.
5. Only if a definite GitHub rejection has already produced a persisted
   `failed` result, and the head/branch is still unchanged, may the operator
   choose the explicit retry button on the disposable PR. Verify the status
   endpoint first. The retry can create a real commit if accepted; never use
   it as a generic “try again” control.

**Expected:** reconciliation is read-only and idempotent. Unknown outcomes
are never automatically retried and are not made retryable just because a
commit was not immediately found. Manual retry rechecks the proposal owner,
write permission, original PR head and branch, failed state, and atomic
publication lock; GitHub `expectedHeadOid` is checked again by the mutation.

**If the result remains unknown:** stop. Preserve the status, inspect the PR
branch and GitHub commit history manually, and contact the repository
operator. Do not create a second approval or attempt another publication.

## Failure inspection

- **GitHub webhook:** repository **Settings → Webhooks → Recent Deliveries**
  shows delivery time, event, response status/body, and redelivery controls.
- **Local Compose API and worker logs:**

  ```bash
  docker compose logs -f agents worker
  ```

- **Service status:**

  ```bash
  docker compose ps
  curl --fail http://localhost:8000/health
  ```

  Health is liveness only. Check PostgreSQL and Redis container health
  separately with `docker compose ps`.
- **Job status:** use the authenticated
  `GET /v1/github/jobs/{job_id}` endpoint. It checks current repository
  authorization and reports persisted/RQ state. The API response from the
  webhook also contains the job ID.
- **Proposal/publication:** use the authenticated
  `GET /v1/github/fixes/{proposal_id}/status` endpoint or Dashboard. For local
  PostgreSQL, inspect status-only fields without selecting source code or
  credentials:

  ```sql
  SELECT id, review_id, publication_status, publication_attempt_count,
         commit_sha, commit_url, publication_error
  FROM fix_proposals
  ORDER BY id DESC
  LIMIT 10;
  ```

- **API response classes:** invalid webhook signature is 401; missing webhook
  secret or unavailable queue is 503; stale PR head/branch is 409; expired
  session is 401; CSRF/origin failure or insufficient repository permission
  is 403; OpenAI, Gemini, and GitHub provider problems may be 4xx/5xx. Preserve response
  status and request time when reporting an issue, but redact all secrets,
  cookies, tokens, and private code.

## Cleanup

1. Stop local services with `docker compose down`. This preserves named
   volumes. Remove local test data only after confirming the Compose project
   and volume names belong to this disposable run; do not remove shared
   volumes.
2. Remove the temporary HTTPS tunnel and delete its temporary access/config.
3. Delete or revoke the test GitHub App authorization/session, narrowly scoped
   test token, and repository webhook secret/token when no longer needed.
4. Delete the disposable repository/PR only after confirming no one else
   needs its audit trail. GitHub PR reviews/commits may remain in history.
5. Revoke test credentials at their providers. Remove local `.env` only if it
   belongs to this test and its path has been inspected; never commit it.

## Known limitations and deployment blockers

- Standard Compose and the native Render API do not provide Docker-based
  validation capability. Use `validate_fix=false` there or build a separate
  isolated validation service; do not grant the API container unrestricted
  Docker daemon access.
- The worker relies on static server-side `GITHUB_TOKEN` rather than the
  interactive user's OAuth token. Scope it narrowly; it can publish review
  comments on webhook-triggered PRs.
- Webhook worker reviews can create externally visible PR comments. Only use
  disposable repositories and clearly testable code.
- OpenAI receives private PR diffs; Gemini receives target source code and
  finding context when proposing a fix. Obtain data-owner approval and review
  applicable data-retention/processing terms before testing proprietary
  source.
- OpenAI findings and Gemini proposals are model outputs and can be absent,
  incorrect, or incomplete. Structural validation checks patch scope, not
  semantic correctness. Docker validation is optional and is not a guarantee
  of correctness.
- A timeout or interrupted commit request is inherently ambiguous. A missing
  commit during reconciliation does not prove GitHub did not accept it.
  Unknown outcomes remain blocked from retry.
- The API applies migrations on startup; PostgreSQL deployments must allow
  the API to connect and apply the current Alembic head before serving traffic.
  Keep API and worker on the same database and Redis. Validate migrations
  against the target database before a production rollout.
- `docker-compose.yml` contains a local-only PostgreSQL password. Never reuse
  it outside local development.
- `.env.example` sets `SESSION_COOKIE_SECURE=false` for local HTTP and
  `SESSION_COOKIE_SAMESITE=lax`. Do not carry those values into a production
  deployment. Production requires HTTPS, a stable private
  `SESSION_ENCRYPTION_KEY`, secure cookies, a correct callback URL, exact
  `WEB_ORIGIN`, and all required provider/database/queue secrets.
- The root `.env` file was present during this audit but was not read. It is
  ignored by Git; independently verify it contains only local test
  credentials and is not tracked or copied into frontend build variables.
