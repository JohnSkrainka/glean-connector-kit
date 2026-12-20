"""HubSpot companies and deals, and who may see them."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

import httpx

from connector_kit.auth import OAuth2
from connector_kit.definition import Directory, Facet, Lookup, ObjectType, SourceDefinition
from connector_kit.feeds import Api, CursorInBody, Listing, split
from connector_kit.models import Permissions, User
from connector_kit.rows import Row, labelled, parse_time
from connectors.hubspot.search import API_VERSION, ModifiedSearch, count
from connectors.hubspot.webhooks import WEBHOOK

ADMINS = "crm-admins"
PAGES = CursorInBody("results", cursor="paging.next.after", param="after")


def _recently_archived(row: Row, since: datetime | None) -> bool:
    # There is no filter on archive time, so read the recycle bin (90 days) and filter here.
    archived_at = parse_time(row.get("archivedAt"))
    return since is None or archived_at is None or archived_at >= since


def _crm_object(
    name: str,
    singular: str,
    label: str,
    type_id: str,  # HubSpot's numeric type, used in record URLs
    title: str,
    body: Mapping[str, str],  # property -> label
    facets: Mapping[str, str],
) -> ObjectType:
    """HubSpot lays out every object type the same way, so they differ only in properties."""
    # HubSpot returns only the properties it is asked for.
    wanted = [title, *body, *facets, "hubspot_owner_id", "hs_lastmodifieddate"]
    properties = tuple(dict.fromkeys(wanted))
    path = f"/crm/objects/{API_VERSION}/{name}"
    page = {"limit": "100"}
    return ObjectType(
        name=name,
        label=label,
        document_type=singular,
        document_id=f"{singular}-{{id}}",
        feed=Listing(path, PAGES, page | {"properties": ",".join(properties), "archived": "false"}),
        changes=ModifiedSearch(name, properties),
        deletions=Listing(
            path, PAGES, page | {"properties": "", "archived": "true"}, where=_recently_archived
        ),
        lookup=Lookup(
            f"{path}/{{id}}",
            {"properties": ",".join(properties)},
            is_gone=lambda row: bool(row.get("archived")),
        ),
        title=f"properties.{title}",
        url=f"https://app.hubspot.com/contacts/{{portal_id}}/record/{type_id}/{{id}}",
        body=labelled(*((f"properties.{name}", text) for name, text in body.items())),
        created_at="createdAt",
        updated_at="updatedAt",
        owner="properties.hubspot_owner_id",
        facets=tuple(Facet(name, text, f"properties.{name}") for name, text in facets.items()),
    )


COMPANIES = _crm_object(
    "companies", "company", "Company", "0-2",
    title="name",
    body={
        "description": "Description", "domain": "Domain", "industry": "Industry",
        "city": "City", "state": "State",
    },
    facets={"industry": "Industry", "lifecyclestage": "Lifecycle stage"},
)  # fmt: skip
DEALS = _crm_object(
    "deals", "deal", "Deal", "0-3",
    title="dealname",
    body={
        "description": "Description", "amount": "Amount", "dealstage": "Stage",
        "closedate": "Close date",
    },
    facets={"dealstage": "Deal stage", "pipeline": "Pipeline"},
)  # fmt: skip


def directory(api: Api) -> Directory:
    """Access goes to the owner, the owner's primary team and the configured admins. See ADR 0002.

    A record with no owner, or whose owner was deactivated, matches nothing here, which leaves it
    to the admins.
    """
    path, params = f"/crm/owners/{API_VERSION}", {"archived": "false", "limit": "100"}
    # Queues are owners too, but have no email and cannot sign in.
    owners = [o for o in PAGES.rows(api, path, params) if o.get("email")]
    admins = {email.lower() for email in split(api.settings["admin_emails"])}
    groups = {ADMINS: {o["id"] for o in owners if o["email"].lower() in admins}}
    for owner in owners:
        for team in owner.get("teams", []):
            groups.setdefault(_team_group(team), set()).add(owner["id"])
    return Directory(
        users=tuple(User(o["id"], o["email"], _name(o)) for o in owners),
        groups={name: frozenset(members) for name, members in groups.items()},
        by_field={"properties.hubspot_owner_id": {o["id"]: _owned_by(o) for o in owners}},
        always=Permissions(groups=frozenset({ADMINS})),
    )


def _owned_by(owner: Row) -> Permissions:
    teams = (_team_group(t) for t in owner.get("teams", []) if t.get("primary"))
    return Permissions(users=frozenset({owner["id"]}), groups=frozenset(teams))


def _team_group(team: Mapping[str, Any]) -> str:
    return f"team-{team['id']}"  # IDs, because names can change and can contain spaces


def _name(owner: Row) -> str:
    name = f"{owner.get('firstName') or ''} {owner.get('lastName') or ''}".strip()
    return name or str(owner["email"])


def daily_limit_reached(response: httpx.Response) -> bool:
    try:
        return bool(response.json().get("policyName") == "DAILY")
    except ValueError:
        return False


HUBSPOT = SourceDefinition(
    name="hubspot",
    label="HubSpot",
    datasource="hubspotcrm",
    display_name="HubSpot CRM",
    category="CRM",
    home_url="https://app.hubspot.com/contacts/{portal_id}",
    url_regex=r"https://app\.hubspot\.com/contacts/{portal_id}/record/.*",
    base_url="https://api.hubapi.com",
    settings={"portal_id": None, "admin_emails": ""},
    auth=OAuth2(
        authorize_url="https://app.hubspot.com/oauth/authorize",
        # The date-versioned endpoint. HubSpot deprecates /oauth/v1/token on 2027-02-16.
        token_path="/oauth/2026-09/token",  # noqa: S106 - a path, not a secret
        scopes=(
            "oauth",
            "crm.objects.companies.read",
            "crm.objects.deals.read",
            "crm.objects.owners.read",
        ),
    ),
    objects=(COMPANIES, DEALS),
    directory=directory,
    total=lambda api: sum(count(api, t.name) for t in (COMPANIES, DEALS)),
    webhook=WEBHOOK,
    is_quota_exhausted=daily_limit_reached,
)
