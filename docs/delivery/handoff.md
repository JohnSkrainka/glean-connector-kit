# HubSpot to Glean: handoff

For the team that will own the connector after go-live.

## Contents

- What it does and its limits: [integration spec](hubspot-integration-spec.md)
- What to do when an alarm fires: [runbook](runbook.md)
- Test results and sign-off: [UAT checklist](uat-checklist.md)
- Why it works this way: [design decisions](../adr)

## What is running

Each environment has its own copy of everything. Names start with `gc-staging-hubspot` or `gc-prod-hubspot`.

| Resource | Purpose |
| --- | --- |
| ECS scheduled tasks | Full crawl at 08:00 UTC, incremental every 15 minutes |
| Two Lambda functions and a queue | Webhook updates |
| DynamoDB table | Last sync time, last document count and the run lock |
| Two secrets | HubSpot connection, and the Glean token |
| Dashboard and alarms | Sync success rate against a 95% target, documents indexed, duration |

## First deployment

1. Run Terraform in `infra/bootstrap` once per AWS account, then set the GitHub environment variables that
   `deploy.yml` reads. Require a reviewer on the `prod` environment. Set the repository variable
   `DEPLOY_ENABLED` to `true`; releases are skipped without it.
2. Run the staging release. The first smoke test **will fail**, because the secrets are still empty.
3. Put `{"client_id": "...", "client_secret": "..."}` in the `source` secret and `{"token": "..."}` in the
   `glean` secret.
4. In the HubSpot app, allow the redirect address `http://localhost:8400/callback`. Then authorize it as a
   HubSpot super admin. This writes tokens straight to the secret:

   ```bash
   CONNECTOR_SECRET_ID=gc-staging-hubspot/source uv run connector auth-hubspot
   ```

5. With the environment variables from the task definition set, create the Glean datasource:

   ```bash
   uv run connector register hubspot
   ```

6. Subscribe the HubSpot app to company and deal creation, deletion, restore, merge and property-change
   events. Use the `webhook_url` Terraform output with `hubspot` added to the end.
7. Run the staging release again. The smoke test performs the first full crawl.

## Training session (45 minutes)

1. What gets indexed, and who can see it (10)
2. The dashboard and what normal looks like (10)
3. Practice: trigger the deletion guard in staging and work through the runbook (15)
4. Questions, and who to call (10)

## Contacts

| Role | Name | Contact |
| --- | --- | --- |
| Customer CRM admin | | |
| Customer Glean admin | | |
| Connector owner | | |
| Escalation | | |

## Calendar

| When | What |
| --- | --- |
| Quarterly | Review the success rate, the administrator list and access to both secrets |
| Before March 2028 | Move off HubSpot API version 2026-09 |
