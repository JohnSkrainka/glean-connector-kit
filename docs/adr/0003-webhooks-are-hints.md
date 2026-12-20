# ADR 0003: Webhooks are hints

**Status:** accepted

## Context

Webhook events can arrive late, twice or out of order, and a source gives up on them eventually. HubSpot, for
example, drops an event after about 24 hours of failed retries. Applying events in arrival order could resurrect
a deleted record.

## Decision

An event only tells us that a record needs another look. The processor reads the record's current state
from the source, then indexes it, or deletes it if it is gone. Processing an event twice, or in the wrong
order, ends in the same place.

The receiver checks the signature and timestamp, puts record IDs on a queue and answers within
HubSpot's 5 second limit. No customer data goes on the queue. After 5 failures a message moves to a
dead-letter queue, which has an alarm.

Each source's definition says how to check its signature. HubSpot and Zendesk both work this way.

## Consequences

- Each event costs an API read. Duplicates within a batch are collapsed.
- Webhooks are an optimisation. If they stop entirely, the 15 minute incremental sync still catches up,
  so a webhook outage means slower updates and not missing data.
- Webhook runs do not count towards the sync success rate, because their volume would hide a failing
  crawl.
