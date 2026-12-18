# Glean Connector Kit

A small kit for building [Glean](https://www.glean.com) connectors, and two connectors built on it:
**HubSpot** (companies and deals) and **GitHub** (issues and pull requests).

A connector author describes the source: how to list records, what changed, and who can see what.
The kit does the rest: sync ordering, retries, deletion safety, permission uploads, data-quality
checks, metrics and deployment.

```mermaid
flowchart LR
    HS[HubSpot API] -->|"full crawl, nightly<br/>incremental, every 15 min"| ECS[Sync task<br/>ECS Fargate]
    HS -->|webhooks| RX[Receive<br/>Lambda] --> Q[SQS] --> PR[Process<br/>Lambda]
    ECS --> ST[(SQLite staging<br/>+ SQL checks)] --> GL[Glean Indexing API]
    PR --> GL
    ECS <--> DB[(DynamoDB<br/>watermark, lock)]
    ECS & PR <--> SM[Secrets Manager]
    ECS & PR --> CW[CloudWatch<br/>dashboard, alarms]
```

## Try it

No HubSpot, Glean or AWS account needed. You need [uv](https://docs.astral.sh/uv/).

```bash
uv run python scripts/demo.py
```

The demo runs the real CLI over HTTP against mock HubSpot and Glean servers. It shows a crawl under
rate limiting, an incremental sync that moves access and deletes a record, a truncated crawl being
refused, and a team change that forces a re-crawl.

```bash
uv run pytest
```

## What is real and what is mocked

| Part | Status |
| --- | --- |
| Glean client | The official `glean-api-client` SDK. Point `GLEAN_SERVER_URL` at a real instance to switch. |
| Glean server | **Mocked**; I don't have an instance. [The mock](src/mocks/glean.py) validates requests with the SDK's own models and enforces documented upload and naming rules. It applies changes at once, while real Glean processes them asynchronously. |
| HubSpot server | **Mocked** from HubSpot's public API docs (version 2026-09). Not yet run against a live portal. |
| GitHub | Reading issues is tested against the live public API with `uv run pytest -m live`. Private repositories are tested with fakes. |
| AWS | Terraform is validated and has plan-time tests. DynamoDB, SQS and Secrets Manager code is tested with `moto`. **Not yet deployed**, so the release workflows are untested and switched off. |

## Design decisions

- [Deletion safety](docs/adr/0001-deletion-safety.md): a Glean bulk upload replaces the whole index,
  so a crawl that comes back short could wipe it.
- [Permission mapping](docs/adr/0002-hubspot-permissions.md): what HubSpot's API does not reveal about
  access, and why gaps resolve to "hidden".
- [Webhooks are hints](docs/adr/0003-webhooks-are-hints.md): events say which record to re-read, which
  makes duplicates and reordering harmless.

## Layout

| Path | Contents |
| --- | --- |
| [`src/connector_kit`](src/connector_kit) | The kit. Knows nothing about any particular source. |
| [`src/connectors`](src/connectors) | HubSpot and GitHub. To add one, see [Writing a connector](docs/writing-a-connector.md). |
| [`src/connector_app`](src/connector_app) | CLI and Lambda entry points. |
| [`src/mocks`](src/mocks) | Mock Glean and HubSpot servers. |
| [`infra`](infra) | Terraform: one reusable module, used by staging and prod. |
| [`docs/delivery`](docs/delivery) | Customer-facing documents: [integration spec](docs/delivery/hubspot-integration-spec.md), [UAT and acceptance](docs/delivery/uat-checklist.md), [handoff](docs/delivery/handoff.md), [runbook](docs/delivery/runbook.md). |

## Releases

`main` goes to staging on Fridays. The workflow runs a real sync there and records the image digest
if it succeeds. On Mondays production deploys that same digest, after approval. Nothing is rebuilt
in between.

## How this was built

I built this with Claude Code. It wrote much of the code, tests and documentation from my direction.
