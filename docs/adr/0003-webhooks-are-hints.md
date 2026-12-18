# ADR 0003: Webhooks are hints

**Status:** accepted

## Context

HubSpot may deliver webhook events late, twice or out of order, and drops them after about 24 hours of
failed retries. Applying events in arrival order could resurrect a deleted record.

## Decision

An event only tells us that a record needs another look. The processor reads the record's current state
from HubSpot, then indexes it, or deletes it if it is gone. Processing an event twice, or in the wrong
order, ends in the same place.

The receiver checks HubSpot's v3 signature and timestamp, puts record IDs on a queue and answers within
HubSpot's 5 second limit. No customer data goes on the queue. After 5 failures a message moves to a
dead-letter queue, which has an alarm.

## Consequences

- Each event costs an API read. Duplicates within a batch are collapsed.
- Webhooks are an optimisation. If they stop entirely, the 15 minute incremental sync still catches up,
  so a webhook outage means slower updates and not missing data.
- Webhook runs do not count towards the sync success rate, because their volume would hide a failing
  crawl.
