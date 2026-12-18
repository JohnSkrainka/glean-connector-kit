# ADR 0002: HubSpot permission mapping

**Status:** accepted; confirm with each customer during scoping

## Context

In HubSpot, each user has a view setting per object type: everything, their team's records, or their
own. The owners API returns people and teams but not those settings. So the connector can see who a
record belongs to, but not everyone who is allowed to open it.

## Decision

Grant only what the API can prove:

| Principal | Why |
| --- | --- |
| The record's owner | Owners can see their own records. |
| Members of the owner's **primary** team | Matches "team" visibility. The owner's extra teams do not get access. |
| `crm-admins`, a configured list of emails | Super admins can see everything, but the API does not identify them. |

Records with no owner, or whose owner was deactivated, are visible to `crm-admins` only. No record is
ever made visible to all users.

Access can also change without any record changing:

- **Someone joins or leaves a team:** memberships are uploaded on every run.
- **An owner's primary team changes, or an owner is deactivated:** every record they own needs new
  permissions. The connector stores a fingerprint of owners and primary teams, and a change turns the
  next incremental run into a full crawl.

## Consequences

- People with "view everything" who are not listed as admins see **less** in Glean than in HubSpot. This
  will come up in UAT, so it is in the integration spec and the UAT checklist.
- Someone restricted to "owned only" could see **more** in Glean than in HubSpot: their teammates'
  records. Customers who use that setting should map owner-only access instead, a one-line change in
  `map_permissions`.
- A revoked user keeps access until the next run, up to 15 minutes, plus Glean's processing time.
