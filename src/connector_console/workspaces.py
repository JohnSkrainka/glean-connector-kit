"""What the page needs to know about each source: sample data, and how people edit it.

To show another source, give it a mock, describe it with a `Workspace` here and add it to
`WORKSPACES`. Syncing, the diagram and the data viewer need no changes.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

from fastapi import FastAPI

from connector_kit.definition import SourceDefinition
from connectors.hubspot.source import ADMINS, HUBSPOT
from connectors.zendesk import ALL_TICKETS, ZENDESK
from mocks import hubspot as mock_hubspot
from mocks import zendesk as mock_zendesk
from mocks.base import MockApi

# The same people use every source, so one search in Glean can span them.
PEOPLE = {"1": "Ana", "2": "Ben", "3": "Cam", "9": "Riley"}
ADMIN = "9"


def email_of(person: str) -> str:
    return f"{PEOPLE[person].lower()}@example.com"


class Workspace(ABC):
    """One mock source with sample data, edited the way its users would."""

    definition: ClassVar[SourceDefinition]
    teams: ClassVar[dict[str, str]]  # ID -> name
    team_word: ClassVar[str]
    owner_word: ClassVar[str]
    admin_group: ClassVar[str]  # the Glean group that sees everything
    team_group: ClassVar[str]  # prefix of the Glean groups that stand for teams
    sample_edit_label: ClassVar[str]
    team_note: ClassVar[str]  # what moving someone between teams means for a sync

    mock: MockApi
    env: dict[str, str]
    secrets: dict[str, str]

    @abstractmethod
    def app(self) -> FastAPI: ...

    @abstractmethod
    def rows(self) -> Iterator[tuple[str, str, dict[str, Any]]]:
        """Every record, deleted ones included: object type, ID and raw JSON."""

    @abstractmethod
    def is_deleted(self, row: dict[str, Any]) -> bool: ...

    @abstractmethod
    def owner_of(self, row: dict[str, Any]) -> str: ...

    @abstractmethod
    def team_of(self, person: str) -> str: ...

    @abstractmethod
    def set_team(self, person: str, team: str) -> None: ...

    @abstractmethod
    def create(self, kind: str, title: str, owner: str) -> str:
        """Returns the new record's ID."""

    @abstractmethod
    def update(self, kind: str, record_id: str, title: str | None, owner: str | None) -> None: ...

    @abstractmethod
    def delete(self, kind: str, record_id: str) -> None: ...

    @abstractmethod
    def sample_edit(self) -> tuple[str, str] | None:
        """Makes one realistic change. Returns the record, or None if there is nothing left."""

    def find(self, kind: str, record_id: str) -> dict[str, Any] | None:
        return next((row for k, i, row in self.rows() if (k, i) == (kind, record_id)), None)

    def describe(self) -> dict[str, Any]:
        """The words the page uses for this source."""
        types = {t.document_type or t.name: t.label for t in self.definition.objects}
        groups = {f"{self.team_group}{i}": f"{n} {self.team_word}" for i, n in self.teams.items()}
        return {
            "label": self.definition.label,
            "kinds": {t.name: t.label for t in self.definition.objects},
            "types": types,
            "teams": self.teams,
            "team_word": self.team_word,
            "owner_word": self.owner_word,
            "groups": groups | {self.admin_group: "Administrators"},
            "sample_edit_label": self.sample_edit_label,
            "team_note": self.team_note,
        }


def _last_week() -> datetime:
    return datetime.now(UTC) - timedelta(days=7)


# --- HubSpot --------------------------------------------------------------------------------------

COMPANIES = (  # name, owner, industry, city
    ("Alpine Outfitters", "1", "Retail", "Boulder"),
    ("Blue Mesa Dental", "2", "Healthcare", "Gunnison"),
    ("Canyon Freight", "3", "Logistics", "Grand Junction"),
    ("Dry Creek Brewing", "1", "Food and drink", "Fort Collins"),
    ("Elkhorn Realty", "2", "Real estate", "Estes Park"),
    ("Front Range Solar", "3", "Energy", "Denver"),
    ("Grand Valley Orchards", "1", "Agriculture", "Palisade"),
    ("High Plains Credit Union", "2", "Finance", "Greeley"),
)
DEALS = (  # name, owner, amount, stage
    ("Alpine Outfitters: renewal", "1", "48000", "contractsent"),
    ("Blue Mesa Dental: new clinic", "2", "125000", "qualifiedtobuy"),
    ("Canyon Freight: fleet expansion", "3", "310000", "presentationscheduled"),
    ("Dry Creek Brewing: taproom", "1", "22000", "closedwon"),
    ("Elkhorn Realty: pilot", "2", "9500", "appointmentscheduled"),
    ("Front Range Solar: phase two", "3", "640000", "contractsent"),
    ("Grand Valley Orchards: harvest", "1", "37500", "qualifiedtobuy"),
    ("High Plains Credit Union: rollout", "2", "88000", "presentationscheduled"),
    ("Inbound lead, not yet assigned", "", "15000", "appointmentscheduled"),
)


class HubSpotWorkspace(Workspace):
    definition = HUBSPOT
    teams: ClassVar = {"10": "West", "20": "East"}
    team_word = "team"
    owner_word = "Owner"
    admin_group = ADMINS
    team_group = "team-"
    sample_edit_label = "Edit a sample deal"
    team_note = (
        "Moving someone between teams edits no record, so HubSpot sends no webhook. "
        "The next sync will notice and run a full crawl, because each record lists its team."
    )
    _titles: ClassVar = {"companies": "name", "deals": "dealname"}

    def __init__(self) -> None:
        self.mock: mock_hubspot.MockHubSpot = mock_hubspot.MockHubSpot()
        self.env = {"HUBSPOT_PORTAL_ID": "555", "HUBSPOT_ADMIN_EMAILS": email_of(ADMIN)}
        self.secrets = {
            "client_id": mock_hubspot.CLIENT_ID,
            "client_secret": mock_hubspot.CLIENT_SECRET,
            "refresh_token": self.mock.refresh_token,
        }
        for person, team in (("1", "10"), ("2", "20"), ("3", "10"), (ADMIN, "")):
            self.set_team(person, team)
        when = _last_week()
        for name, owner, industry, city in COMPANIES:
            values = {"name": name, "hubspot_owner_id": owner, "industry": industry, "city": city}
            self.mock.create("companies", when, **values, state="Colorado")
        for name, owner, amount, stage in DEALS:
            values = {"dealname": name, "hubspot_owner_id": owner, "amount": amount}
            self.mock.create("deals", when, **values, dealstage=stage, pipeline="default")

    def app(self) -> FastAPI:
        return mock_hubspot.create_app(self.mock)

    def rows(self) -> Iterator[tuple[str, str, dict[str, Any]]]:
        for kind, rows in self.mock.objects.items():
            for record_id, row in rows.items():
                yield kind, record_id, row

    def is_deleted(self, row: dict[str, Any]) -> bool:
        return bool(row["archived"])

    def owner_of(self, row: dict[str, Any]) -> str:
        return str(row["properties"].get("hubspot_owner_id", ""))

    def team_of(self, person: str) -> str:
        owner = next(o for o in self.mock.owners if o["id"] == person)
        return str(owner["teams"][0]["id"]) if owner["teams"] else ""

    def set_team(self, person: str, team: str) -> None:
        self.mock.add_owner(person, email_of(person), *([(team, True)] if team else []))

    def create(self, kind: str, title: str, owner: str) -> str:
        return self.mock.create(
            kind, None, **{self._titles[kind]: title, "hubspot_owner_id": owner}
        )

    def update(self, kind: str, record_id: str, title: str | None, owner: str | None) -> None:
        values = {self._titles[kind]: title, "hubspot_owner_id": owner}
        self.mock.update(
            kind, record_id, None, **{k: v for k, v in values.items() if v is not None}
        )

    def delete(self, kind: str, record_id: str) -> None:
        self.mock.archive(kind, record_id)

    def sample_edit(self) -> tuple[str, str] | None:
        """Raises the first deal's amount, as someone in sales might."""
        for kind, record_id, row in self.rows():
            if kind == "deals" and not self.is_deleted(row):
                amount = int(row["properties"].get("amount") or 0) + 1000
                self.mock.update(kind, record_id, None, amount=str(amount))
                return kind, record_id
        return None


# --- Zendesk --------------------------------------------------------------------------------------

BILLING, TECHNICAL = "30", "40"
TICKETS = (  # subject, group, assignee, priority, description
    ("Alpine Outfitters: invoice has the wrong address", BILLING, "1", "high",
     "Our March invoice still shows the old Pearl Street store."),
    ("Alpine Outfitters: sign-in fails after SSO change", TECHNICAL, "2", "urgent",
     "Nobody at the warehouse can sign in since we changed identity providers."),
    ("Blue Mesa Dental: add seats for the new clinic", BILLING, "3", "normal",
     "We open in Crested Butte next month and need 12 more seats."),
    ("Canyon Freight: export times out", TECHNICAL, "2", "high",
     "The fleet export stops at about 40,000 rows."),
    ("Dry Creek Brewing: refund for duplicate charge", BILLING, "1", "normal",
     "We were charged twice on the 3rd."),
    ("Elkhorn Realty: question about trial limits", BILLING, "", "low",
     "How many listings can we import during the pilot?"),
    ("Front Range Solar: API returns old readings", TECHNICAL, "2", "urgent",
     "The meter endpoint is six hours behind."),
    ("Grand Valley Orchards: change billing contact", BILLING, "3", "low",
     "Please send invoices to our new bookkeeper."),
    ("High Plains Credit Union: security questionnaire", TECHNICAL, "", "normal",
     "Our auditors need the attached questionnaire filled in."),
    ("Spam report, not yet routed", "", "", "low", "Unsubscribe me please."),
)  # fmt: skip
PRIORITIES = ("low", "normal", "high", "urgent")


class ZendeskWorkspace(Workspace):
    definition = ZENDESK
    teams: ClassVar = {BILLING: "Billing", TECHNICAL: "Technical"}
    team_word = "group"
    owner_word = "Assignee"
    admin_group = ALL_TICKETS
    team_group = "group-"
    sample_edit_label = "Edit a sample ticket"
    team_note = (
        "Moving someone between groups edits no ticket, so Zendesk sends no webhook. The next "
        "sync updates the group's members, with no full crawl, because tickets name the group."
    )

    def __init__(self) -> None:
        self.mock: mock_zendesk.MockZendesk = mock_zendesk.MockZendesk()
        self.env = {"ZENDESK_SUBDOMAIN": "example"}
        self.secrets = {"token": mock_zendesk.TOKEN}
        for group, name in self.teams.items():
            self.mock.add_group(int(group), name)
        for person, team in (("1", BILLING), ("2", TECHNICAL), ("3", BILLING), (ADMIN, "")):
            self.set_team(person, team)
        for subject, group, assignee, priority, description in TICKETS:
            self.mock.create(
                _last_week(), subject=subject, description=description, priority=priority,
                group_id=_number(group), assignee_id=_number(assignee),
            )  # fmt: skip

    def app(self) -> FastAPI:
        return mock_zendesk.create_app(self.mock)

    def rows(self) -> Iterator[tuple[str, str, dict[str, Any]]]:
        for ticket_id, row in self.mock.tickets.items():
            yield "tickets", str(ticket_id), row

    def is_deleted(self, row: dict[str, Any]) -> bool:
        return bool(row["status"] == "deleted")

    def owner_of(self, row: dict[str, Any]) -> str:
        return str(row["assignee_id"] or "")

    def team_of(self, person: str) -> str:
        return next((str(g) for agent, g in self.mock.memberships if agent == int(person)), "")

    def set_team(self, person: str, team: str) -> None:
        role = (
            {"role": "admin", "ticket_restriction": None}
            if person == ADMIN
            else {"role": "agent", "ticket_restriction": "groups"}
        )
        groups = [int(team)] if team else []
        self.mock.add_agent(int(person), email_of(person), *groups, **role)

    def create(self, kind: str, title: str, owner: str) -> str:
        return str(self.mock.create(None, subject=title, **self._assigned_to(owner)))

    def update(self, kind: str, record_id: str, title: str | None, owner: str | None) -> None:
        changes: dict[str, Any] = {} if title is None else {"subject": title}
        changes |= {} if owner is None else self._assigned_to(owner)
        self.mock.update(int(record_id), **changes)

    def delete(self, kind: str, record_id: str) -> None:
        self.mock.delete(int(record_id))

    def sample_edit(self) -> tuple[str, str] | None:
        """Moves the first ticket to the next priority."""
        for kind, record_id, row in self.rows():
            if not self.is_deleted(row):
                following = (PRIORITIES.index(row["priority"]) + 1) % len(PRIORITIES)
                self.mock.update(int(record_id), priority=PRIORITIES[following])
                return kind, record_id
        return None

    def _assigned_to(self, person: str) -> dict[str, int | None]:
        """Zendesk keeps a ticket in a group its assignee belongs to. Unassigning keeps it."""
        if not person:
            return {"assignee_id": None}
        return {"assignee_id": int(person), "group_id": _number(self.team_of(person))}


def _number(value: str) -> int | None:
    return int(value) if value else None


WORKSPACES: dict[str, type[Workspace]] = {
    w.definition.name: w for w in (HubSpotWorkspace, ZendeskWorkspace)
}
