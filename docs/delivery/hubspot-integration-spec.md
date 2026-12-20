# HubSpot to Glean: integration spec

Agreed with the customer before development starts. Items marked **Confirm** need an answer from them.

## Scope

Companies and deals become searchable in Glean, with access limited as described below. Contacts, tickets,
notes, emails and attachments are out of scope for this release.

## Needed from the customer

| Item | Who | Needed by |
| --- | --- | --- |
| HubSpot super admin to approve the connection | CRM admin | Kickoff |
| HubSpot sandbox or test account | CRM admin | Kickoff |
| Glean indexing API token and server URL | Glean admin | Kickoff |
| Emails of people who should see every record | CRM admin | Design review |
| Three or more UAT testers in different teams | Project sponsor | One week before UAT |

Credentials are entered straight into AWS Secrets Manager. Do not send them by email or chat.

## Field mapping

| Glean field | Company | Deal |
| --- | --- | --- |
| ID | `company-{id}` | `deal-{id}` |
| Title | `name` | `dealname` |
| Link | HubSpot record page | HubSpot record page |
| Searchable text | `description`, `domain`, `industry`, `city`, `state` | `description`, `amount`, `dealstage`, `closedate` |
| Filters | `industry`, `lifecyclestage` | `dealstage`, `pipeline` |
| Owner | `hubspot_owner_id` | `hubspot_owner_id` |

**Confirm:** should `amount` be searchable? Anyone who can see a deal in Glean will see it.

## Who can see what

A record is visible to its owner, the owner's primary team, and the named administrators. Unassigned
records are visible to administrators only. HubSpot does not share individual view settings through its
API, so someone with "view everything" in HubSpot will see fewer records in Glean unless they are named
as an administrator. **Confirm** whether anyone is restricted to "owned only", which needs a stricter rule.

## Freshness

| Change | Usually appears within |
| --- | --- |
| Created, edited or deleted record | A minute or two, through webhooks; 15 minutes if they are delayed |
| Someone changes team, or an owner is deactivated | 15 minutes, plus the length of a full crawl |
| Anything missed | The next nightly crawl |

Glean then needs its own processing time.

## HubSpot API usage

Version `2026-09`, read-only.

| Endpoint | Use | Scope |
| --- | --- | --- |
| `POST /oauth/2026-09/token` | Get and refresh access tokens | `oauth` |
| `GET /crm/objects/2026-09/{companies,deals}` | Full crawl, and archived records | `crm.objects.companies.read`, `crm.objects.deals.read` |
| `GET /crm/objects/2026-09/{type}/{id}` | Re-read after a webhook | Same |
| `POST /crm/objects/2026-09/{type}/search` | Changes since the last sync, and totals | Same |
| `GET /crm/owners/2026-09` | People and teams | `crm.objects.owners.read` |

## Known limitations

- Pipeline and stage filters show HubSpot's internal values. Custom pipelines use numeric IDs.
- Every incremental sync reads the whole recycle bin (90 days), because HubSpot cannot filter it by date.
- If over 10,000 records share one modified time, for example after an import, a full crawl runs instead.
- HubSpot supports an API version for 18 months. Review this integration before **March 2028**.
