"""The definition dataclass, using a made-up source small enough to read in one go."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import httpx
import pytest

from connector_kit.auth import BearerToken, NoAuth
from connector_kit.definition import Directory, Facet, Lookup, ObjectType, SourceDefinition
from connector_kit.feeds import CursorInBody, LinkHeader, Listing, NextUrl
from connector_kit.http import ApiError
from connector_kit.models import Permissions, User
from connector_kit.rest import connect
from connector_kit.rows import labelled, pick
from connector_kit.secrets import MemorySecretStore
from connectors.registry import CONNECTORS

# --- a whole source -------------------------------------------------------------------------------

NOTE = ObjectType(
    name="note",
    label="Note",
    feed=Listing("/notes", CursorInBody("items", cursor="next", param="after")),
    lookup=Lookup("/notes/{id}"),
    title="title",
    url="https://notes.test/{team}/{id}",
    owner="author",
    body=labelled(("text", "Text"), (lambda row: row["id"] * 2, "Twice")),
    facets=(Facet("kind", "Kind", "meta.kind"),),
)

NOTES = SourceDefinition(
    name="notes",
    label="Notes",
    datasource="notes",
    display_name="Notes",
    category="KNOWLEDGE_HUB",
    home_url="https://notes.test/{team}",
    url_regex="https://notes.test/{team}/.*",
    base_url="https://{team}.notes.test",
    settings={"team": None},
    auth=NoAuth(),
    objects=(NOTE,),
    directory=lambda api: Directory(
        users=(User("ana", "ana@example.com", "Ana"),),
        groups={"staff": frozenset({"ana"}), "readers": frozenset()},
        by_field={
            "author": {"ana": Permissions(users=frozenset({"ana"}))},
            "shelf": {"": Permissions(groups=frozenset({"staff"}))},
        },
        always=Permissions(groups=frozenset({"readers"})),
    ),
)
ROW = {
    "id": "7", "title": "Plan", "author": "ana", "text": "Hi", "meta": {"kind": "memo"},
    "created_at": "2026-01-01T00:00:00Z", "updated_at": None,
}  # fmt: skip


def open_source(responses, definition=NOTES, secrets=None, **env):
    """Connects to canned responses, keyed by path and query."""
    asked = []

    def answer(request):
        address = request.url.raw_path.decode()
        asked.append(address)
        found = responses[address]
        return found if isinstance(found, httpx.Response) else httpx.Response(200, json=found)

    client = httpx.Client(transport=httpx.MockTransport(answer))
    env = {"NOTES_TEAM": "acme"} | env
    store = MemorySecretStore(secrets or {})
    return connect(definition, store, env, client=client, sleep=lambda _: None), asked


def with_feed(feed, **changes):
    return replace(NOTES, objects=(replace(NOTE, feed=feed, **changes),))


def test_a_definition_is_all_a_source_needs():
    source, asked = open_source(
        {"/notes": {"items": [ROW], "next": "n2"}, "/notes?after=n2": {"items": [{"id": "8"}]}}
    )
    first, second = (source.map_document(r) for r in source.list_all())
    assert asked == ["/notes", "/notes?after=n2"]
    assert (first.title, first.url, first.owner_id) == ("Plan", "https://notes.test/acme/7", "ana")
    assert first.body == "Text: Hi\nTwice: 77"
    assert first.properties == {"kind": "memo"}
    assert first.created_at == datetime(2026, 1, 1, tzinfo=UTC)
    assert source.datasource.home_url == "https://notes.test/acme"
    # Missing values are normal: the document is still usable.
    assert (second.title, second.owner_id, second.updated_at) == ("Untitled note 8", None, None)


def test_grants_add_up_and_gaps_hide():
    source, _ = open_source({"/notes": {"items": [ROW, ROW | {"author": "x", "shelf": "y"}]}})
    both, neither = (source.map_permissions(r) for r in source.list_all())
    assert both == Permissions(frozenset({"ana"}), frozenset({"staff", "readers"}))
    assert neither == Permissions(groups=frozenset({"readers"}))


def test_fingerprint_changes_with_access_but_not_with_membership():
    def fingerprint(**changes):
        directory = replace(NOTES.directory(None), **changes)
        definition = replace(NOTES, directory=lambda api: directory)
        return open_source({}, definition)[0].permission_fingerprint()

    assert fingerprint() == fingerprint(groups={"staff": frozenset()})
    assert fingerprint() != fingerprint(always=Permissions(public=True))
    assert fingerprint() != fingerprint(by_field={})


def test_types_that_share_a_feed_read_it_once():
    memo = replace(NOTE, name="memo", matches=lambda row: row["kind"] == "memo")
    letter = replace(NOTE, name="letter", matches=lambda row: row["kind"] == "letter")
    rows = [{"id": str(n), "kind": kind} for n, kind in enumerate(["memo", "letter", "other"])]
    source, asked = open_source({"/notes": {"items": rows}}, replace(NOTES, objects=(memo, letter)))
    assert [(r.object_type, r.id) for r in source.list_all()] == [("memo", "0"), ("letter", "1")]
    assert asked == ["/notes"]


def test_no_deletion_feed_and_no_total_are_fine():
    source, asked = open_source({})
    assert list(source.list_deleted(datetime.now(UTC))) == []
    assert source.expected_count() is None
    assert asked == []


@pytest.mark.parametrize("status", [404, 410])
def test_lookup_of_a_missing_record(status):
    source, _ = open_source({"/notes/7": httpx.Response(status)})
    assert source.get("note", "7") is None


def test_lookup_does_not_mistake_other_errors_for_deletion():
    source, _ = open_source({"/notes/7": httpx.Response(403)})
    with pytest.raises(ApiError):
        source.get("note", "7")


# --- feeds ----------------------------------------------------------------------------------------


def test_listing_filters_by_time_and_by_row():
    feed = Listing(
        "/notes", LinkHeader(), {"sort": "id"},
        since=lambda when: {"since": str(when.year)},
        where=lambda row, since: row["id"] != "skip",
    )  # fmt: skip
    rows = [{"id": "1"}, {"id": "skip"}]
    source, _ = open_source({"/notes?sort=id&since=2026": rows}, with_feed(feed))
    assert [r.id for r in source.list_changed(datetime(2026, 1, 1, tzinfo=UTC))] == ["1"]


def test_listing_repeats_for_each_item_of_a_setting():
    feed = Listing("/{shelf}/notes", LinkHeader(), each=("shelf", "shelves"))
    definition = replace(with_feed(feed), settings={"team": None, "shelves": ""})
    source, _ = open_source(
        {"/a/notes": [{"id": "1"}], "/b/notes": [{"id": "1"}]}, definition, NOTES_SHELVES="a, b,"
    )
    assert [r.raw["shelf"] for r in source.list_all()] == ["a", "b"]


def test_next_url_stops_when_told_to():
    feed = Listing("/notes", NextUrl("items", url="next", more="more"))
    link = "https://acme.notes.test/notes?page=2"
    pages = {
        "/notes": {"items": [{"id": "1"}], "more": True, "next": link},
        "/notes?page=2": {"items": [{"id": "2"}], "more": False, "next": link},
    }
    source, _ = open_source(pages, with_feed(feed))
    assert [r.id for r in source.list_all()] == ["1", "2"]


# An incomplete list deletes documents, so each of these must raise rather than return less.
@pytest.mark.parametrize(
    ("paging", "body", "message"),
    [
        (CursorInBody("items", "next", "after"), {"error": "x"}, "expected a list"),
        (LinkHeader(), {"error": "x"}, "expected a list"),
        (NextUrl("items", "next", "more"), {"items": [], "more": True}, "no next page"),
        (
            NextUrl("items", "next", "more"),
            {"items": [], "more": True, "next": "https://evil.test/notes"},
            "another site",
        ),
        (
            NextUrl("items", "next", "more"),
            {"items": [], "more": True, "next": "http://acme.notes.test/notes"},
            "another site",
        ),
    ],
)
def test_paging_never_stops_early_or_leaves_the_site(paging, body, message):
    source, asked = open_source({"/notes": body}, with_feed(Listing("/notes", paging)))
    with pytest.raises(ValueError, match=message):
        list(source.list_all())
    assert asked == ["/notes"]


# --- settings and sign-in -------------------------------------------------------------------------


def test_missing_setting_names_the_variable():
    with pytest.raises(ValueError, match="set NOTES_TEAM"):
        connect(NOTES, MemorySecretStore({}), {})


def test_bearer_token_comes_from_the_secrets():
    definition = replace(NOTES, auth=BearerToken())
    with pytest.raises(RuntimeError, match="no 'token'"):
        open_source({}, definition)
    sent = []

    def answer(request):
        sent.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"items": []})

    client = httpx.Client(transport=httpx.MockTransport(answer))
    store = MemorySecretStore({"token": "t"})
    list(connect(definition, store, {"NOTES_TEAM": "acme"}, client=client).list_all())
    assert sent == ["Bearer t"]


def test_pick():
    assert pick({"a": {"b": 0}}, "a.b") == 0
    assert pick({"a": None}, "a.b") is None
    assert pick({"a": 1}, lambda row: row["a"] + 1) == 2


@pytest.mark.parametrize("definition", CONNECTORS.values(), ids=lambda d: d.name)
def test_registered_definitions_are_consistent(definition):
    names = [t.name for t in definition.objects]
    assert len(set(names)) == len(names)
    for kind in definition.objects:
        assert not set(kind.document_type or kind.name) & set(" _")  # a Glean naming rule
        assert "{id}" in kind.document_id
