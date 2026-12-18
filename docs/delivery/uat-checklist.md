# HubSpot to Glean: UAT checklist and acceptance

Run in staging against the customer's HubSpot test account. Testers need different HubSpot teams, and at
least one should be an administrator. A failed permission test stops UAT.

## Before starting

- [ ] A full crawl and at least one incremental sync have succeeded
- [ ] `connector check hubspot` reports the number of records the CRM admin expects
- [ ] Each tester can sign in to Glean with the same email they use in HubSpot

## Tests

| # | Do this | Expect | Result | Tester, date |
| --- | --- | --- | --- | --- |
| 1 | Search for a company you own | It appears, and the link opens the right record | | |
| 2 | Search for a deal owned by someone on your team | It appears | | |
| 3 | Search for a deal owned by another team | **It does not appear** | | |
| 4 | As a non-administrator, search for an unassigned record | **It does not appear** | | |
| 5 | As an administrator, repeat tests 3 and 4 | Both appear | | |
| 6 | Rename a company | The new name appears within 15 minutes | | |
| 7 | Reassign a deal to another team | Your team loses it, and the other team gains it | | |
| 8 | Delete a company | It disappears | | |
| 9 | Restore that company | It comes back | | |
| 10 | Move a user to another team | Their access follows the new team | | |
| 11 | Compare 10 random records with HubSpot | Title, text and owner match | | |
| 12 | Filter deals by stage | Only matching deals are listed | | |

## Open issues

| # | Description | Severity | Owner | Fix before go-live? |
| --- | --- | --- | --- | --- |
| | | | | |

## Acceptance

By signing, the customer confirms that the tests above passed or that exceptions are listed, that the
[known limitations](hubspot-integration-spec.md#known-limitations) are understood, and that the connector
may go to production.

| | Name | Role | Signature | Date |
| --- | --- | --- | --- | --- |
| Customer | | | | |
| Delivery lead | | | | |
