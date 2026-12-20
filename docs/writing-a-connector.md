# Writing a connector

A connector is one [`SourceDefinition`](../src/connector_kit/definition.py), a dataclass. It says where the
data is and how to read it. The kit handles requests, retries, paging, sync order, deletion safety, uploads,
state and metrics.

1. Create `src/connectors/<name>.py` with a definition.
2. Add it to the list in [`registry.py`](../src/connectors/registry.py).
3. Add a `module` block to each file in `infra/envs`. Set `enable_webhooks = true` if the source has them.

That is enough for the command line and for deployment. The web console needs two more things, because it has
made-up data to show and edit: a mock server in [`src/mocks`](../src/mocks), and a class in
[`workspaces.py`](../src/connector_console/workspaces.py). HubSpot and Zendesk have both. GitHub has only a mock.

[Zendesk](../src/connectors/zendesk.py) is the best one to copy: one file, and the first source written this way.
[`test_definition.py`](../tests/test_definition.py) has a complete made-up source in about 40 lines.

## What goes in a definition

| Field | What it holds |
| --- | --- |
| `auth` | `BearerToken`, `OAuth2` or `NoAuth`. `connector auth <name>` works for every OAuth source. |
| `settings` | Names and defaults. `portal_id` of `hubspot` is read from `HUBSPOT_PORTAL_ID`. |
| `objects` | One `ObjectType` per kind of record: where to list it, and which fields become the title, body and filters. |
| `directory` | A function that returns the people, the groups, and what each value of a record's access fields grants. |
| `webhook` | Optional. How to check a signature, and which records an event mentions. |
| `total` | Optional. The source's own record count, which protects the very first crawl. |
| `rate_limit_wait`, `is_quota_exhausted` | Optional. For sources that do not simply answer 429 with `Retry-After`. |

Paging is a choice too: `CursorInBody`, `LinkHeader` or `NextUrl`.

`directory` is the one function every source has to write. Access rules differ too much to be settings, and
they are the part that most needs to be readable.

## When a source does not fit

Write the part that differs and plug it in. HubSpot's search endpoint stops at 10,000 results, so
[`ModifiedSearch`](../src/connectors/hubspot/search.py) implements `Feed`, the same interface as `Listing`.
The rest of HubSpot is still a definition. A source that is not a REST API can implement
[`Source`](../src/connector_kit/source.py) directly, which is all the engine needs.

## Rules that keep data safe

- **A feed must raise if it cannot read everything.** A short list deletes documents. The built-in paging raises
  on an unexpected response, so do not catch its errors.
- **Changes may repeat, but must not be missed.** Raise `FullCrawlRequired` if the source cannot answer.
- **Grant only access you can prove.** A record that matches nothing in `by_field` gets only `always`.
- **Every group you grant must exist in `groups`.** An unknown one blocks the upload.

A change to what `directory` grants forces a full crawl by itself. A change of group members does not need one.

## Questions to answer before writing code

- Does the API expose who can see a record? If not, what is the closest safe approximation?
- How do you learn about deletions, and how long are they kept?
- Does reading a list while records change skip or repeat rows?
- Does the modified time cover every change, including automatic ones?
- What are the rate limits, who shares them, and which are daily?
- Which API version and sign-in method is this, and when is it retired?

## Tests every connector should have

- **A recorded contract.** Add the source to [`test_contract.py`](../tests/test_contract.py), run it once with
  `UPDATE_GOLDEN=1`, and review the file it writes. It pins every document and request.
- **End-to-end behaviour,** as in [`test_zendesk.py`](../tests/test_zendesk.py): an incremental change, a deletion,
  and what each kind of user can and cannot see.
