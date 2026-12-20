# ADR 0001: Deletion safety

**Status:** accepted

## Context

Glean's `/bulkindexdocuments` replaces a datasource. When the last page arrives, any document not in
the upload is deleted. That makes it the only reliable way to clean up deletions we never heard about,
and also the easiest way to destroy an index: a source that returns 200 with half its records looks
like a customer who deleted the other half.

`/indexdocuments` and `/deletedocument` affect only the documents named.

## Decision

| Run | Endpoints | Purpose |
| --- | --- | --- |
| Full, nightly | `bulkindexdocuments` | The source of truth. Removes anything missed. |
| Incremental, every 15 minutes | `indexdocuments`, `deletedocument` | Freshness. Never calls a bulk document endpoint. |
| Webhook | `indexdocuments`, `deletedocument` | Near real time. |

A full crawl is written to a local staging table first. It is uploaded only if:

1. the crawl finished without an error;
2. it is not empty;
3. it is within 10% of the last good crawl, and of the source's own total where one exists;
4. the SQL data-quality checks pass.

Otherwise nothing is sent and the run counts as failed. An empty or short crawl (2 and 3) also sets off the
deletion guard alarm, because a person has to decide whether the drop is real. If it is, they run
`connector sync <name> --mode full --allow-shrink`.

Tiny datasources may always lose up to 5 documents, so that deleting one record of eight does not page
anyone.

Identity uploads replace data too, so a source that returns no users is refused in the same way,
on incremental runs too.

The saved watermark is the time the crawl **started**. A record created or deleted during a crawl can
be wrong in Glean until the next incremental run corrects it.

## Consequences

- A genuine mass deletion needs a human, and stays searchable until they act.
- A loss smaller than 10% gets through, and is repaired by the next complete crawl.
- The staging file needs disk space proportional to the datasource.
- Glean deletes asynchronously, so deleted documents can remain visible for a while after a sync.
