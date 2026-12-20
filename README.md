# Glean Connector Kit

I built this kit to make [Glean](https://www.glean.com) connectors quicker to write and harder to get
wrong. It comes with three:

| Source | What it syncs | In the web console | Webhooks |
| --- | --- | --- | --- |
| **HubSpot** | Companies and deals | Yes | Yes |
| **Zendesk** | Support tickets | Yes | Yes |
| **GitHub** | Issues and pull requests | No, command line only | No |

The console shows HubSpot and Zendesk because together they tell a customer's story: the sale and the support
that follows. GitHub is there to show the kit handles a very different source.

**Adding a source means writing one dataclass.** It says where the data is, how to read it and who can see
it. The kit handles the rest: requests, retries, paging, sync order, deletion safety, permission uploads,
data-quality checks, metrics and deployment. [The whole Zendesk connector](src/connectors/zendesk.py) is one
file of about 150 lines.

```mermaid
flowchart LR
    HS[Source API] -->|"full crawl, nightly<br/>incremental, every 15 min"| ECS[Sync task<br/>ECS Fargate]
    HS -->|webhooks| RX[Receive<br/>Lambda] --> Q[SQS] --> PR[Process<br/>Lambda]
    ECS --> ST[(SQLite staging<br/>+ SQL checks)] --> GL[Glean Indexing API]
    PR --> GL
    ECS <--> DB[(DynamoDB<br/>watermark, lock)]
    ECS & PR <--> SM[Secrets Manager]
    ECS & PR --> CW[CloudWatch<br/>dashboard, alarms]
```

## Run the UI

I made a local web console so you can watch the HubSpot and Zendesk connectors work. You don't need a HubSpot, Zendesk,
Glean or AWS account, because it runs against mock servers with made-up data.

1. Install [uv](https://docs.astral.sh/uv/getting-started/installation/). It takes care of Python and the
   dependencies, so there is no virtual environment to activate.
2. From the root of this repository, start the console:

   ```bash
   uv run connector-console
   ```

3. Your browser opens `http://localhost:8500`. If it doesn't, open that address yourself.
4. Press Ctrl+C in the terminal to stop it. Nothing is saved, so each start is a clean slate.

If port 8500 is taken, pick another with `uv run connector-console --port 8600`. Add `--no-open` to keep
it from opening a browser.

### What to try

- **Run a full crawl**, then switch between people in the Glean panel. Each one sees their
  own records and their team's, and admins see everything.
- **Change a record's owner and run an incremental sync.** Only that record is sent, and access moves with it.
- **Switch to Zendesk and run a sync there too.** Then filter Glean for "Alpine". The company, its renewal and
  a support ticket appear together, which neither tool can show on its own.
- **Turn on webhooks and click "Edit a sample deal" or "Edit a sample ticket".** The edit reaches Glean without
  a sync. Run one sync first, because webhooks only start working after that.
- **Turn on "loses data" and run a full crawl.** The connector refuses to upload the short result,
  so nothing is wiped from Glean.

The diagram lights up the route the data took, based on the requests the connector really made. The viewer
at the bottom shows each document a load added, updated or removed, next to the record it came from.

The console accepts connections from your own computer only.

## Add a source

This is the shape of a connector, shortened from the Zendesk one:

```python
ZENDESK = SourceDefinition(
    name="zendesk",
    base_url="https://{subdomain}.zendesk.com",
    settings={"subdomain": None},  # read from ZENDESK_SUBDOMAIN
    auth=BearerToken(),
    objects=(
        ObjectType(
            name="tickets",
            feed=Listing("/api/v2/incremental/tickets/cursor", NextUrl("tickets", ...)),
            title="subject",
            body="description",
            owner="assignee_id",
            facets=(Facet("status", "Status", "status"),),
        ),
    ),
    directory=directory,  # who the people are, and what they can see
)
```

Most of it is data. `directory` is a function, because every source has its own access rules and I want those to
be easy to read and review. [Writing a connector](docs/writing-a-connector.md) has the full guide.

## Settings for real accounts

Each connector reads its settings from environment variables and its credentials from a secret. The secret is
a JSON object, kept in AWS Secrets Manager when deployed and in `.local/<source>-secrets.json` when run locally.

| Source | Environment variables | Secret |
| --- | --- | --- |
| HubSpot | `HUBSPOT_PORTAL_ID`, and `HUBSPOT_ADMIN_EMAILS` (comma separated) | `client_id` and `client_secret`. `connector auth hubspot` adds the tokens. |
| Zendesk | `ZENDESK_SUBDOMAIN` | `token`, an admin's OAuth access token, and `webhook_secret` if you use webhooks |
| GitHub | `GITHUB_REPOS` (comma separated), and `GITHUB_EMAILS` (a JSON object of login to work email) | `token`, only needed for private repositories and higher rate limits |

`uv run connector check <source>` then reads from the source without sending anything to Glean. To sync, also set
`GLEAN_SERVER_URL` and `GLEAN_INDEXING_API_TOKEN`.

## Run the demo and tests

I also wrote a terminal demo, which runs the real CLI over HTTP against the mock HubSpot and Glean servers. It covers rate
limiting, an access change, a deletion, a truncated crawl being refused, and a team change that forces
a re-crawl.

```bash
uv run python scripts/demo.py
```

To run the tests and the other checks, all on your own machine:

```bash
uv run pytest
uv run mypy
uv run ruff check
```

## What is real and what is mocked

I don't have a Glean instance, a HubSpot portal or a Zendesk account to test against, so I mocked
all three. Here is where each part stands:

| Part | Status |
| --- | --- |
| Glean client | The official `glean-api-client` SDK. Point `GLEAN_SERVER_URL` at a real instance to switch. |
| Glean server | **Mocked.** [My mock](src/mocks/glean.py) validates requests with the SDK's own models and enforces the documented upload and naming rules. It applies changes at once, while real Glean processes them asynchronously. |
| HubSpot server | **Mocked** from HubSpot's public API docs (version 2026-09). Not yet run against a live portal. |
| Zendesk server | **Mocked** from Zendesk's public API docs. Not yet run against a live account. |
| GitHub | Reading issues is tested against the live public API with `uv run pytest -m live`. Private repositories are tested with fakes. |
| AWS | Terraform is validated and has plan-time tests. DynamoDB, SQS and Secrets Manager code is tested with `moto`. **Not yet deployed**, so the release steps are untested. |

## Design decisions

These are the four decisions that shaped the kit most. I wrote up the reasoning behind each one:

- [Deletion safety](docs/adr/0001-deletion-safety.md): a Glean bulk upload replaces the whole index, so a
  crawl that comes back short could wipe it. I check every crawl before it uploads.
- [HubSpot permissions](docs/adr/0002-hubspot-permissions.md): HubSpot's API doesn't say who can see a record,
  so I grant access to its owner, the owner's primary team and a list of admins. The write-up covers where
  that can differ from HubSpot.
- [Webhooks are hints](docs/adr/0003-webhooks-are-hints.md): I use an event only to learn which record to
  re-read, so duplicate and out-of-order events do no harm.
- [Sources are definitions](docs/adr/0004-sources-are-definitions.md): I describe each source with a dataclass and
  keep one shared implementation. Where a source is truly different, it plugs in a small piece of code.

## Layout

| Path | Contents |
| --- | --- |
| [`src/connector_kit`](src/connector_kit) | The kit. Knows nothing about any particular source. |
| [`src/connectors`](src/connectors) | One definition per source. To add one, see [Writing a connector](docs/writing-a-connector.md). |
| [`src/connector_app`](src/connector_app) | CLI and Lambda entry points. |
| [`src/connector_console`](src/connector_console) | The web console, for HubSpot and Zendesk. Works with the mocks only. |
| [`src/mocks`](src/mocks) | Mock Glean, HubSpot, Zendesk and GitHub servers. |
| [`Dockerfile`](Dockerfile) | The image AWS runs for syncs and webhooks. The web console doesn't need it. |
| [`infra`](infra) | Terraform: one reusable module, used by staging and prod, and a one-time setup for the image registry. |
| [`scripts/demo.py`](scripts/demo.py), [`tests`](tests) | The terminal demo, and the tests. |
| [`docs/delivery`](docs/delivery) | Customer-facing documents: [integration spec](docs/delivery/hubspot-integration-spec.md), [UAT and acceptance](docs/delivery/uat-checklist.md), [handoff](docs/delivery/handoff.md), [runbook](docs/delivery/runbook.md). |

## Releases

Releases are run by hand with Terraform, and nothing in this repo runs on GitHub's servers. I build one image,
deploy it to staging and run a real sync there. If that works, production gets the same image digest, with no
rebuild in between. The steps are in the [handoff guide](docs/delivery/handoff.md#releasing).

## How I built this

I built this with Claude Code. I set the direction, and it wrote much of the code, tests and documentation.
