# Writing a connector

1. Create `src/connectors/<name>/source.py` with a class that implements
   [`Source`](../src/connector_kit/source.py) and a `build(secrets, env)` function.
2. Add one line to [`registry.py`](../src/connectors/registry.py).
3. Add a `module` block to each file in `infra/envs`.

The engine, HTTP client, Glean client, state, metrics and alarms need no changes.
[The GitHub connector](../src/connectors/github/source.py) is the shorter example to copy.

## Rules the engine relies on

| Method | Rule |
| --- | --- |
| `list_all` | Raise if anything cannot be read. Never catch an error and stop early: a short list deletes documents. |
| `list_changed` | Include everything modified at or after `since`. Duplicates are fine, gaps are not. Raise `FullCrawlRequired` if the source cannot answer. |
| `list_deleted` | Return nothing if the source has no deletion feed. The nightly crawl will remove those documents. |
| `map_permissions` | Return only access you can prove. The default, an empty `Permissions()`, hides the document. |
| `list_identities` | Include every user and group that `map_permissions` can name. An unknown one blocks the upload. |
| `permission_fingerprint` | Hash whatever affects access without changing a record, such as team assignments or repository visibility. |
| `expected_count` | Return the source's own total if it has one. This protects the very first crawl. |

## Questions to answer before writing code

- Does the API expose who can see a record? If not, what is the closest safe approximation?
- How do you learn about deletions, and how long are they kept?
- Does reading a list while records change skip or repeat rows?
- What are the rate limits, who shares them, and which are daily?
- Which API version is this, and when is it retired?

## Tests every connector should have

Build a fake of the source and run it through `SyncEngine` with the mock Glean, as
[`test_github.py`](../tests/test_github.py) does. Cover paging, an incremental change, a deletion, and
what each kind of user can and cannot see.
