# CI/CD Failure Analysis — November 26, 2026

## Executive summary

The GitHub Actions workflows are starting and executing. The repeated failures
come from three separate problems:

1. The latest listing refresh crashes during normalization because a nullable
   `property_type` value is treated as a string.
2. A previous refresh successfully committed new data, but production did not
   serve the expected refresh within the verification timeout. The production
   endpoint observed during this investigation still returned older data and an
   older response schema.
3. Failure notifications and freshness monitoring cannot send alerts because
   the `REFRESH_ALERT_TO` Actions secret is missing.

Rerunning the workflows alone will not resolve these issues. Fixing normalization
is necessary, but production delivery and alert configuration also need attention.

This document records the investigation findings. No code, repository secrets,
deployment settings, or production services were changed during the investigation.

## Scope and evidence

Repository: [uiuc-housing-serach-website](https://github.com/shuyangzhang-sde/uiuc-housing-serach-website)

Evidence includes GitHub Actions logs, the latest refresh diagnostics artifact,
local source inspection, repository secret and variable names, and a read-only
request to the production status endpoint on November 26, 2026. Secret values
were not inspected. Production observations below describe that request, rather
than a guarantee about subsequent deployments.

| Workflow / run | Result | Relevant evidence |
| --- | --- | --- |
| [Refresh listings — November 26](https://github.com/shuyangzhang-sde/uiuc-housing-serach-website/actions/runs/45893780559) | Failed | All nine scrapers succeeded; normalization crashed before publication. |
| [Refresh listings — November 20](https://github.com/shuyangzhang-sde/uiuc-housing-serach-website/actions/runs/44802720313) | Failed | Validated 1,308 listings and committed refreshed data; production verification timed out. |
| [Refresh listings — November 19](https://github.com/shuyangzhang-sde/uiuc-housing-serach-website/actions/runs/44602698419) | Failed | JSJ validation rejected a listing with missing availability. |
| [Monitor listing freshness — November 26](https://github.com/shuyangzhang-sde/uiuc-housing-serach-website/actions/runs/45786451139) | Failed | Alert delivery failed because email recipients were not configured. |
| [Web, mobile, and shared packages — November 18](https://github.com/shuyangzhang-sde/uiuc-housing-serach-website/actions/runs/44273960887) | Succeeded | Both `check` and `backend-auth` jobs passed. |

The latest application CI run passed, but this does not establish that the latest
code and data reached production. Application checks, data refresh, delivery
verification, and monitoring are separate parts of the system.

## Finding 1: normalization crashes on an explicit null value

### Observed failure

The November 26 refresh completed all nine scrapers on their first attempt and
loaded **1,331 records** into the normalization step:

| Source | Listing count |
| --- | ---: |
| Bankier Apartments | 28 |
| Green Street Realty | 526 |
| JSJ Property Management | 81 |
| MHM Properties | 37 |
| Octave | 11 |
| Roland Realty | 102 |
| Seven07 | 12 |
| Smile Student Living | 142 |
| Universities Group | 392 |

The Actions console reported the wrapper error:

```text
RuntimeError: Command failed with exit 1; see pipeline.log
```

The underlying exception was present in `pipeline.log`, inside the uploaded
`refresh-diagnostics-45893780559-1` artifact:

```text
File "pipeline/normalize.py", line 184, in normalize
    "property_type": infer_property_type(unit_type, record.get("property_type", "").strip()),
AttributeError: 'NoneType' object has no attribute 'strip'
```

### Root cause

In [`pipeline/normalize.py`](../pipeline/normalize.py), the expression
`record.get("property_type", "")` returns the default only when the key is absent.
When the key exists with JSON `null`, Python receives `None`, and calling
`.strip()` raises an exception.

The existing source validation checks required fields such as address, URL, and
availability, but it does not reject or normalize nullable optional text fields.
Consequently, a record can pass scraper validation and still crash normalization.

The diagnostics confirm the failing field, but do not identify the exact source
or listing containing it. The downloaded artifact did not include the staged raw
JSON files. The older local raw files normalized without errors, so they do not
reproduce the current upstream data condition.

### Impact and recommended correction

This run stopped before geocoding, refreshed-data commit, and production
verification. Its freshly scraped records were not published.

Handle explicit nulls before trimming optional text fields. For this field, the
minimal correction is:

```python
infer_property_type(unit_type, (record.get("property_type") or "").strip())
```

Audit other optional text fields using the same `.get(..., "").strip()` pattern.
Keep required-field validation strict, and define deliberate behavior for invalid
non-string values rather than silently converting arbitrary objects to strings.
Add regression coverage for explicit nulls, missing fields, ordinary strings,
and existing property-type inference.

## Finding 2: refreshed repository data is not reaching the observed production endpoint

### Observed failure

The November 20 run progressed beyond scraping and normalization:

```text
Validated refresh 44802720313.1: 1308 listings
[main d2559aa] data: refresh listings 2026-11-20
```

After committing and pushing the refreshed data, production verification waited
approximately 15 minutes and failed:

```text
RuntimeError: Production delivery verification failed: Expected run 44802720313.1; production reports unknown
```

During this investigation, [the production status endpoint](https://illinirent.com/api/status)
returned:

```json
{
  "last_scraped": "2026-11-14",
  "last_scraped_at": "2026-11-14T23:11+00:00",
  "listing_count": 1306,
  "property_count": 622
}
```

The response omitted `refresh` and `freshness`, which the current
[`backend/main.py`](../backend/main.py) status handler returns.

### Interpretation and remaining uncertainty

The observed production response did not reflect the current backend response
schema or the November 20 refresh. The verification failure is therefore a real
delivery mismatch, rather than evidence that scraping failed on that run.

The available Actions logs do **not** establish the exact deployment cause.
Railway deployment logs and service settings must be inspected to distinguish
between an outdated deployment, an incorrect deployment branch, a failed or
disabled automatic deployment, or a frontend proxy pointing to another backend.

The current refresh workflow publishes files through a Git commit and then polls
production. It relies on the external deployment configuration to deliver those
files; the Git push alone does not prove production has updated.

### Recommended investigation

1. Check the Railway backend service's deployed commit, connected repository,
   deployment branch, automatic deployment settings, and recent build/start logs.
2. Compare the direct backend `/api/status` response with the response through
   `illinirent.com` to verify the Vercel proxy target.
3. Confirm that the deployed application contains both the current status handler
   and the accepted snapshot plus `refresh-status.json` receipt.
4. Verify that production reports the expected refresh `run_id`, database hash,
   source counts, and fresh source-check timestamps.

Do not increase the verification timeout without first identifying why production
serves the older response. The separate Railway Volume migration described in
[`automated-refresh-reliability.md`](automated-refresh-reliability.md) is a plan;
this investigation did not establish that it has been implemented or deployed.

## Finding 3: alert recipients are not configured

### Observed failure

Both the refresh failure-notification job and the independent freshness monitor
raised:

```text
RuntimeError: Email not configured: set RESEND_API_KEY and REFRESH_ALERT_TO in Actions secrets
```

Repository secret-name inspection confirmed that `RESEND_API_KEY` exists, while
`REFRESH_ALERT_TO` is absent. The job environment also showed an empty
`REFRESH_ALERT_TO` value.

### Root cause and impact

[`scripts/refresh_ops.py`](../scripts/refresh_ops.py) requires both the API key
and at least one recipient before attempting to call Resend. The missing
recipient causes notification failure before any provider request.

This is a separate configuration issue. It does not cause the normalization crash
or deployment mismatch, but it prevents those failures from reaching the operator
by email. The monitor also returns a failure when production freshness is unhealthy;
configuring email alone does not make production fresh.

### Recommended correction

Set the repository Actions secret `REFRESH_ALERT_TO` to the intended operator
email address, or comma-separated recipient addresses. The workflows currently
read this value from `secrets`, so adding only a repository variable will not
satisfy the existing configuration.

`RESEND_FROM_ADDRESS` is optional because the script has a default sender. Any
actual sender/provider restrictions still need verification after recipients are
configured. Email delivery was not tested during this investigation.

## Historical failure: missing JSJ availability

The November 19 run stopped with:

```text
RuntimeError: jsj: JSJ Property Management: missing availability in row 62
```

This was a different input-validation failure. JSJ passed validation in the latest
November 26 run, so this historical error is not the current immediate blocker.
It illustrates why failures should be classified by run and stage instead of
assuming every red workflow has the same cause.

## Recommended repair order and acceptance criteria

| Order | Action | Acceptance criteria |
| --- | --- | --- |
| 1 | Fix nullable text handling and add regression coverage. | Explicit `property_type: null` no longer crashes normalization; existing inference and required-field safeguards remain valid. |
| 2 | Run the relevant refresh tests and manually execute a complete refresh. | All sources validate, normalization and geocoding finish, and a coherent snapshot and refresh receipt are committed. |
| 3 | Resolve the production deployment or routing mismatch. | Production serves the current response schema and the exact accepted refresh run ID and snapshot hash; verification passes. |
| 4 | Configure alert recipients and validate notification delivery. | Failure notifications can reach the intended operator, and the freshness monitor completes successfully once production is fresh. |

Alert configuration can be completed independently while the code and deployment
issues are addressed. Final verification should cover the entire path from source
checks to the production response, rather than stopping at a successful scrape or
Git commit. A controlled real email test requires explicit authorization to send.

## Investigation limitations

- Railway and Vercel deployment logs/settings were not available in the evidence
  reviewed, so the exact production-delivery cause remains unconfirmed.
- The staged raw payload that triggered the latest null failure was not retained
  in the downloaded diagnostics; its specific source and listing are unconfirmed.
- No fixes, workflow reruns, deployments, secret changes, or real emails were
  performed as part of this analysis.

## Follow-up: committed fix and live workflow verification

The initial investigation above was read-only. In the subsequent authorized
repair, commit [`8650e22`](https://github.com/shuyangzhang-sde/uiuc-housing-serach-website/commit/8650e22497defcf97ae8538aab1d057ee9e1a781)
added null-safe optional text normalization and seven regression tests, together
with this analysis document. Missing/null optional text now becomes an empty
string; malformed non-string values raise a field-specific `ValueError`.
Required source-field validation remains unchanged.

Local validation passed all 41 Python tests on Python 3.14. Comparing all 1,306
existing local listings with the previous implementation produced identical
normalized output. All 1,306 also normalized successfully after explicitly setting
`property_type` to null. Tests include writing and checking a SQLite snapshot in
a temporary directory without modifying repository snapshots or making network
requests.

The fix was pushed to `main`, and a new manual refresh was dispatched:
[run 45899613179](https://github.com/shuyangzhang-sde/uiuc-housing-serach-website/actions/runs/45899613179).
Its `Test refresh safeguards` step passed on the GitHub runner's Python 3.12.
Vercel also reported a successful deployment of commit `8650e22`.

The live refresh then passed the entire scrape/normalize/geocode/snapshot
validation step and committed **1,331 listings** in
[`1fd75f6`](https://github.com/shuyangzhang-sde/uiuc-housing-serach-website/commit/1fd75f6d5ab7d4501342e38a19128e2984977760)
at `2026-11-26T21:44:50Z`. The published receipt records run ID
`45899613179.1`, snapshot date `2026-11-26`, and SHA-256
`1c390787f83ab2e0d05083b2e2ef1e3df48439b773be1394f0d451f87246d780`.
All nine sources succeeded on their first attempt. This verifies the
normalization fix against a real GitHub Actions refresh, not just local tests.

The newly committed raw data also identifies a concrete null-valued input:
`data/green_street_raw.json` contains one `property_type: null` record, for
`1 O'Neil Ct, Champaign, IL 61820` (`2 Bedroom`). The fixed normalizer accepted
this record. This identifies the condition in the new run; the original failed
run's staged payload was not retained for an exact record-by-record comparison.

### Railway inspection

Read-only inspection of the Railway production service established:

- Project: `proactive-recreation`; service: `alluring-joy`.
- The active deployment was `9a655fb5-149b-40a4-a220-17d3ae424e3a`, with commit
  `5a012c54cf9044a0d159c516544d1aec0b882a5d` (`data: refresh listings 2026-11-14`).
- The service source and repository picker still displayed
  `emmazhang-ai-sde/uiuc-housing-serach-website`; the current GitHub repository
  name is `shuyangzhang-sde/uiuc-housing-serach-website`.
- GitHub resolves both names to the same repository ID, `1246303760`, and the
  same current `main` commit. These are not two separate repositories.
- The connected branch is `main`, automatic deployment is enabled, `Wait for CI`
  is disabled, and no watch-path filters were listed.
- Deployment history, with skipped deployments visible, did not contain the
  recent pushed commit during inspection.
- The direct Railway endpoint and the public site's status proxy returned the
  same November 14 data and older response schema. This rules out a mismatch
  introduced only by the site's proxy for these requests.

The confirmed blocker is that the Railway service has not created a deployment
for the newer GitHub commits. A stale repository/integration binding after the
repository owner-name change is a leading hypothesis, not a verified root cause.
There is no new Railway build failure log for those commits to analyze because
no corresponding deployment appears in the inspected history.

The next deployment action is to refresh/reconnect the existing repository
integration, verify access to the same repository under its current name, and
deploy the latest `main` commit. Railway's
[GitHub autodeploy troubleshooting guide](https://docs.railway.com/deployments/github-autodeploys)
also recommends checking GitHub access, deployment history, watch paths, and
webhook service status. Repository connection, permissions, and production
settings were not changed during this inspection.

## Follow-up: production deployment repair

The manual refresh above ultimately failed its production verification at
`2026-11-26T21:59:51Z`: it expected `45899613179.1`, while production still
reported no refresh ID. Its failure-notification job also failed because
`REFRESH_ALERT_TO` remained unset. Normalization and data publication had already
completed successfully.

After explicit authorization to reconnect and deploy, the existing Railway
service's repository source was changed from the old owner name to
`shuyangzhang-sde/uiuc-housing-serach-website`, keeping the same repository,
production service, and `main` branch. The reviewed staged change contained only
the repository source setting. Applying it created deployment
`f7cffcf1-d590-4c1d-ae7a-9a0c355188a9` for commit `12b1bd6`.

### Additional blocker: Node auto-detection for the Python backend

The newly available build logs showed this Nixpacks plan:

```text
setup    nodejs_24, npm-9_x
install  npm ci
build    npm run build
start    uvicorn backend.main:app --host 0.0.0.0 --port $PORT
```

The repository root now contains an npm workspace. Automatic detection selected
Node for a service that needs Python and Uvicorn, leaving no Python dependency
installation in the build plan. This is separate from the stale source connection.

Commit `9518b6e` makes the backend build explicit:

- `railway.toml` selects `DOCKERFILE` and `Dockerfile.backend`.
- The Dockerfile uses Python 3.12 and installs `requirements-backend.txt`, which
  contains the FastAPI runtime dependencies already used by this project.
- It copies backend code, pipeline helpers, configuration, and accepted snapshots.
  A Dockerfile-specific context allowlist excludes local environment files and
  frontend/mobile dependencies.
- Uvicorn uses Railway's `PORT`; the existing production healthcheck is retained.

This uses Railway's documented
[Dockerfile build configuration](https://docs.railway.com/config-as-code/reference).
The existing broader requirements file remains available for local tools and
scraping; the backend image installs its dedicated runtime requirements.

Local verification built a Linux amd64 image, passed all nine existing backend
authentication/event tests inside the Python 3.12 container, checked the snapshot
hash/run ID and fresh status through FastAPI, and started the image's actual CMD
with `PORT=8080`. An HTTP request to that running container returned 1,331 listings
and refresh ID `45899613179.1`; unauthenticated listing access remained rejected.
The temporary verification container was stopped and removed afterward.

### Docker start-command correction

The automatic deployment of `9518b6e`,
`77495437-da02-4ab6-8e3c-3b7f6d2ce15b`, built and published the Python image.
Its startup logs then exposed a Docker-specific override problem:

```text
Error: Invalid value for '--port': '$PORT' is not a valid integer.
```

Railway's configured start-command override passed `$PORT` literally rather than
using the Dockerfile's shell-based CMD. Commit `65bef8c` therefore wraps the
configured override in `sh -c` with `exec` and `${PORT:-8080}`. Running that exact
TOML command in the tested image with a non-default `PORT=8091` successfully
served `/api/status` over HTTP. The temporary container was stopped and removed.

An intermediate refresh run (`45904976009`) was canceled after the startup fix
advanced `main`, so it would not attempt to push data from its older checkout.
A fresh manual run on the final startup-fix commit was dispatched:
[45905145501](https://github.com/shuyangzhang-sde/uiuc-housing-serach-website/actions/runs/45905145501).

### Production recovery verified

Railway automatically deployed `65bef8c` as
`9bbd8b5e-f65f-476a-b044-287f798e3f76`; the dashboard reported an active,
successful deployment. Both the direct Railway URL and
`https://illinirent.com/api/status` then returned:

```json
{
  "last_scraped": "2026-11-26",
  "listing_count": 1331,
  "refresh_run_id": "45899613179.1",
  "freshness_state": "fresh"
}
```

The example above selects and flattens the nested refresh/freshness fields for
readability. Running `python scripts/refresh_ops.py verify --timeout 60` against
the real public endpoint passed, including refresh ID, snapshot hash, and
freshness checks.

The independent
[freshness-monitor workflow, run 45905296954](https://github.com/shuyangzhang-sde/uiuc-housing-serach-website/actions/runs/45905296954),
was also manually dispatched and completed successfully. No alert-recipient
secret was added, so this successful healthy-state check does not establish that
failure email delivery is configured.

### Full refresh and subsequent rollout

Run `45905145501` passed scraping, normalization, geocoding, and snapshot
validation, then published data commit `b493c74`. Its new refresh ID is
`45905145501.1` and snapshot SHA-256 is
`c379975af985fe3e47aee550101b0a82ea3a619e8aa53a5a2500307ffb21bcc7`.
Railway automatically received the bot's push and created deployment
`eb57abe1-5a41-4e9c-9d76-27e1c0ac5e7f`, proving that automatic triggering was
working again.

That deployment initialized in 13 seconds and built in 16 seconds, but failed
after 5 minutes 28 seconds at **Create container**, before application logs or
healthchecks started. Railway reported: "An unknown error occurred." This is a
separate rollout failure; the available evidence does not establish its internal
platform cause. The previous healthy production deployment remained available.
One redeployment of the same commit and configuration was requested to retry
container creation without changing application code.

### Final result

The same-configuration deployment retry succeeded. At
`2026-11-26T22:42:13Z`, Actions printed:

```text
Production serves verified refresh 45905145501.1
```

[Refresh run 45905145501](https://github.com/shuyangzhang-sde/uiuc-housing-serach-website/actions/runs/45905145501)
completed with **success**. The refresh job passed all steps, including safeguards,
real scraping/normalization, data commit, production verification, and diagnostics
upload; the failure-notification job was skipped. Both the direct Railway backend
and the public status proxy were independently checked and served **1,331
listings**, refresh ID `45905145501.1`, the exact expected database hash, and
`fresh` status.

The verified outcome is that normalization handles the real null input, the
Railway repository connection now triggers on pushes, the backend builds with
Python, the configured start command expands its port correctly, and the latest
refresh reaches production. One automatic data rollout encountered a Railway
container-creation error and required a manual same-configuration retry; this
run therefore does not establish that platform rollout errors cannot recur.

Remaining operational configuration is unchanged:

- `REFRESH_ALERT_TO` is still missing, so failure email delivery remains
  unconfigured even though healthy monitoring now passes.
- `REFRESH_HEARTBEAT_URL` is still missing. The heartbeat step succeeded by
  emitting its documented warning and skipping the external check-in; no
  external dead-man monitor was verified.

No email was sent and no alert-recipient, heartbeat, access-permission, or
authentication setting was changed during the deployment repair.

## Follow-up: operational alert configuration

After the deployment repair, the operator supplied an alert recipient and
authorized one test email. `REFRESH_ALERT_TO` was saved as a repository Actions
secret. The recipient address is intentionally not included in this public
document.

The first send attempt exposed an additional sender-domain issue: the default
`hello@illinirent.com` address was rejected by Resend with HTTP 403. Read-only
inspection of the existing Resend account showed that the project's older
`uiuc-housing-ai.com` domain still had verified DKIM and sending SPF records.
Its separate receiving record was failed, but sending remained enabled.

The repository Actions variable `RESEND_FROM_ADDRESS` was therefore set to
`IlliniRent <hello@uiuc-housing-ai.com>`, using the existing verified sending
domain without changing DNS. The same operational email helper then sent the
authorized, clearly labeled test message. Resend's sent-email API reported
`last_event: delivered` at the subsequent check. This confirms acceptance by the
recipient's mail server, not whether the operator opened it or whether it was
placed in the inbox instead of spam.

The email test used the existing local Resend credential and operational helper;
it did not retrieve the encrypted GitHub Actions API-key secret. The Actions
recipient and sender settings were independently confirmed present.

For the external dead-man monitor, the operator approved Healthchecks.io's free
plan and registration using the alert mailbox, completed login, and supplied the
new check's ping URL. The agent's browser did not share that login session, so
check creation was completed by the operator. The requested schedule is the
existing daily `0 6 * * *` schedule in `America/Chicago`, with a 12-hour grace
window for scheduler delays and refresh completion. The saved schedule and email
integration in Healthchecks.io were not independently inspected by the agent.

The supplied URL was saved as the repository Actions secret
`REFRESH_HEARTBEAT_URL`; its presence was confirmed without printing its value.
The URL is not stored in repository files or this document. The workflow sends
the success ping only after production delivery verification.

A new manual end-to-end refresh was dispatched to verify the configured secret
from the actual GitHub runner:
[run 45915114364](https://github.com/shuyangzhang-sde/uiuc-housing-serach-website/actions/runs/45915114364).

That run encountered an independent Green Street failure before normalization:
Playwright timed out waiting 30 seconds for visible
`div.property-outer-wrapper` elements on each of three attempts. The refresh was
rejected, data publication and production verification were skipped, and the
success heartbeat was correctly skipped. The failure-notification job succeeded
using the actual Actions secrets and sender variable. Resend also reported the
corresponding failure email as `delivered`, verifying the real Actions alert
path in addition to the earlier locally initiated test.

The external check URL was separately tested with a neutral `/log` request.
Healthchecks returned HTTP 200 and `OK`, confirming the check exists and accepts
requests. The documented
[log endpoint](https://healthchecks.io/docs/http_api/) records connectivity
diagnostics without signaling refresh success or failure or changing check
status. No success signal was sent for the failed refresh.

One new manual run on a fresh runner was started to distinguish a transient
source/network failure from a repeatable issue:
[45915732564](https://github.com/shuyangzhang-sde/uiuc-housing-serach-website/actions/runs/45915732564).

### Heartbeat verification completed

The fresh-runner retry completed successfully. Green Street and all remaining
sources passed, and the workflow validated **1,331 listings**. At
`2026-11-27T00:22:44Z`, the production verification step confirmed refresh ID
`45915732564.1`, followed immediately by:

```text
External success heartbeat delivered.
```

The heartbeat step used the actual `REFRESH_HEARTBEAT_URL` Actions secret and
received HTTP 200 from the configured endpoint. The missing-configuration warning
was absent. The earlier neutral `/log` test independently confirmed that the
provided check exists and accepts requests. The public production endpoint was
also checked and returned this exact refresh ID, 1,331 listings, the expected
database hash, and `fresh` status.

Data was committed as `10ebe7d`; no application-code changes were needed for
the retry. The successful retry does not identify the precise cause of the
earlier Green Street timeout, but it confirms the issue was not persistent on
the fresh runner.

Operational configuration is now present: `REFRESH_ALERT_TO` and
`REFRESH_HEARTBEAT_URL` are repository Actions secrets, and
`RESEND_FROM_ADDRESS` is an Actions variable using the verified sending domain.
Actual Actions failure email delivery and success heartbeat delivery have both
been exercised. An intentionally overdue Healthchecks alert was not simulated;
the service's schedule and notification-channel settings remain operator-managed.
