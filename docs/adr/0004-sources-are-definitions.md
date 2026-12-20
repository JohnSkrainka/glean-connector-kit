# ADR 0004: Sources are definitions

**Status:** accepted

## Context

The first two connectors each had their own class for reading, paging, signing in and mapping. The engine was
shared, but a third connector would have repeated most of the rest. Only a few things really differ between
sources: addresses, field names, paging style, and who can see what.

## Decision

A source is a `SourceDefinition`, a frozen dataclass. One class, `RestSource`, turns any definition into the
`Source` interface that the engine already used, so the engine did not change.

Where settings are not enough, the definition holds a function or a small object instead of more settings:

- `directory` is always a function, because access rules are logic.
- `Feed` can be implemented by hand, as HubSpot's capped search does.

Access is expressed as data: for each field of a record, what each value grants. That one table gives both the
document permissions and the fingerprint that detects access changes, so the two cannot drift apart.

## Zendesk access

| Agent | Tickets they can see in Glean |
| --- | --- |
| Admin, or an agent with no restriction | All, except in private groups they do not belong to |
| Restricted to groups | Their groups' tickets |
| Restricted to assigned or organization tickets | Tickets assigned to them |
| On a custom role with no restriction shown | Tickets assigned to them |

Zendesk's docs do not say what an empty restriction means for a custom role, so the connector does not assume it
means everything. Enterprise accounts use custom roles, so confirm this with each customer. Ticket comments are
not indexed, because some are private notes.

## Consequences

- HubSpot and GitHub were moved without changing their documents or requests. `tests/golden` holds recordings made
  before the move.
- The permission fingerprint is calculated differently, so the first incremental run after upgrading becomes a
  full crawl.
- A definition is checked by tests and types, not by the engine at run time. `test_definition.py` covers the
  mistakes that could lose data.
