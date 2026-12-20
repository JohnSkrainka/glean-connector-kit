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

1. Once per AWS account, create a versioned S3 bucket for Terraform's state, then run Terraform in
   `infra/bootstrap`. It creates the image registry.
2. Follow [Releasing](#releasing) for staging, up to and including `terraform apply`. The secrets it creates are
   empty, so scheduled syncs will fail, and may set off alarms, until step 5 is done.
3. Put `{"client_id": "...", "client_secret": "..."}` in the `source` secret and `{"token": "..."}` in the
   `glean` secret.
4. In the HubSpot app, allow the redirect address `http://localhost:8400/callback`. Then authorize it as a
   HubSpot super admin. This writes tokens straight to the secret:

   ```bash
   CONNECTOR_SECRET_ID=gc-staging-hubspot/source uv run connector auth hubspot
   ```

5. With the environment variables from the task definition set, create the Glean datasource:

   ```bash
   uv run connector register hubspot
   ```

6. Subscribe the HubSpot app to company and deal creation, deletion, restore, merge and property-change
   events. Use the `webhook_url` Terraform output with `hubspot` added to the end.
7. Run a sync by hand, as described in the [runbook](runbook.md#run-a-sync-by-hand). The first one is a full crawl.

## Releasing

Releases are run by hand by someone with AWS access. Production always gets an image that has already worked in
staging.

1. Build the image and push it to the registry from `infra/bootstrap`. Use
   `docker build --platform linux/amd64 --provenance=false`: AWS runs it on x86-64, and Lambda rejects
   multi-manifest images.
2. Note the image's `sha256` digest. In `infra/envs/staging`, run `terraform init -backend-config="bucket=<bucket>"`,
   then `terraform apply` with `image` set to `<registry>@sha256:<digest>`. The other variables are at the top of
   `main.tf`. Keep their values in a `.tfvars` file for each environment.
3. Run an incremental sync by hand and check that it succeeds. Record the digest in your release notes.
4. After approval, do the same in `infra/envs/prod` with the same digest. Do not rebuild.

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
