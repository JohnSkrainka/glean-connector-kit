# HubSpot connector runbook

Replace `prod` with `staging` as needed. Logs are in CloudWatch under `/gc-prod-hubspot/sync` (syncs) and
`/aws/lambda/gc-prod-hubspot-*` (webhooks).

Every run logs a JSON line. Start with this CloudWatch Logs Insights query:

```
fields @timestamp, Mode, SyncSuccess, DocumentsIndexed, DocumentsDeleted, Error
| filter ispresent(SyncSuccess) | sort @timestamp desc | limit 50
```

## Run a sync by hand

In the ECS console, run a task from the `gc-prod-hubspot` definition using the same network settings as the
schedule. Override the command with `sync,hubspot,--mode,full` or `sync,hubspot,--mode,incremental`. Repeating
a sync is always safe.

## Alarm: deletion guard

A crawl found far fewer records than expected. **Nothing was uploaded, and search still works.**

1. Read the counts in `Error`.
2. Ask the CRM admin whether a large deletion was intended.
3. **If it was,** run a sync with `sync,hubspot,--mode,full,--allow-shrink`.
4. **If it was not,** do not use `--allow-shrink`. Usual causes are a lost scope, the wrong HubSpot account, or
   a HubSpot incident. Run `connector check hubspot` and compare its count with HubSpot.

`the source returned no users` has the same meaning for people: check the `crm.objects.owners.read` scope.

## Alarm: heartbeat

No sync has succeeded for 3 hours. Check in this order:

1. **Errors in the log.** Use the table below.
2. **`skipped: a sync ... is already running` every time.** Check for a long-running task in ECS. If there is none,
   a task was killed and left its lock. It expires after 6 hours, or delete the item with key `lock#hubspotcrm`
   from the state table. Never delete it while a task is running.
3. **No log lines at all.** Look at stopped tasks in ECS. An image or networking error is shown there.

## Alarm: success rate

Less than 95% of syncs succeeded over 24 hours. Group failures by `Error`:

| Error | Cause | Action |
| --- | --- | --- |
| `invalid_grant`, or 400 from `/oauth/` | The customer uninstalled the app, or the refresh token was revoked | Authorize again (handoff, step 4) |
| 401 from HubSpot | The token was rejected before it expired | Authorize again |
| 403 from HubSpot | A scope is missing | Compare with the scopes in the integration spec |
| `QuotaExhausted` | The account's daily API limit is used up, perhaps by another app | It resets at midnight in the account's time zone. Ask the CRM admin what else is running |
| 401 from Glean | The indexing token was revoked or has expired | Replace the value in the `glean` secret |
| `QualityError: unknown_principal` | A record refers to a team or user that was not uploaded | A bug in the connector. Escalate |

## Alarm: webhook dead letters

Some updates failed 5 times. The incremental sync has probably already covered them, so search is likely correct.
Find the cause in the `process` function's log, fix it, then use **Start DLQ redrive** in the SQS console.

If HubSpot reports 401 responses from our endpoint, the signature check is failing. Check that the client secret
matches the app, and that the URL in HubSpot matches the Terraform output exactly, including `/hubspot`. The
`receive` function caches the secret, so redeploy it after changing the value.

## "I can't find a record" or "I shouldn't see this"

1. Note the record's owner and the owner's primary team in HubSpot.
2. Apply the rules in [who can see what](hubspot-integration-spec.md#who-can-see-what). Most reports are people
   with "view everything" in HubSpot who are not on the administrator list.
3. If someone sees a record that the rules say they should not, **treat it as a security incident**: disable the
   datasource in Glean first, then investigate.

## Roll back

Find the previous image digest in the last good production run of the release workflow. Set
`/glean-connectors/staging/verified-digest` in SSM Parameter Store to it, then run the production release. State is
compatible in both directions unless the release notes say otherwise.
