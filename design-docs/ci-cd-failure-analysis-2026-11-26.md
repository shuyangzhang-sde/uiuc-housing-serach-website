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
