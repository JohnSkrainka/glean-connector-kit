"""End-to-end behaviour: connector, engine and real Glean SDK against the two mocks."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from connector_kit.engine import EngineConfig, GuardTripped, Mode, QualityError
from connector_kit.http import ApiError
from connector_kit.models import Permissions
from connector_kit.rest import RestSource
from connector_kit.state import LockHeld, run_lock

ALL = ["Acme", "Acme renewal", "Birch", "Unassigned"]


def test_full_crawl_indexes_everything(world):
    result = world.engine().run(Mode.FULL)
    assert result.success
    assert result.indexed == 4
    assert world.titles == ALL


def test_first_incremental_becomes_a_full_crawl(world):
    assert world.engine().run(Mode.INCREMENTAL).mode == Mode.FULL
    assert world.titles == ALL


def test_incremental_picks_up_creates_updates_and_deletes(world):
    world.engine().run(Mode.FULL)
    world.hub.create("deals", dealname="New deal", hubspot_owner_id="2")
    world.hub.update("companies", world.acme, name="Acme Corp")
    world.hub.archive("companies", world.birch)
    world.glean.calls.clear()

    result = world.engine().run(Mode.INCREMENTAL)

    assert result.mode == Mode.INCREMENTAL
    assert result.deleted == 1
    assert world.titles == ["Acme Corp", "Acme renewal", "New deal", "Unassigned"]
    # The endpoint that replaces the whole index must never see a partial result.
    assert "bulkindexdocuments" not in world.glean.calls


def test_full_crawl_removes_documents_deleted_without_a_trace(world):
    world.engine().run(Mode.FULL)
    del world.hub.objects["companies"][world.birch]
    world.engine().run(Mode.INCREMENTAL)
    assert "Birch" in world.titles
    world.engine().run(Mode.FULL)
    assert "Birch" not in world.titles


def test_failed_incremental_is_retried_from_the_same_point(world):
    world.engine().run(Mode.FULL)
    before = world.state.load("hubspotcrm")
    world.hub.update("companies", world.acme, name="Acme Corp")
    world.glean.failures = [(400, {})]
    with pytest.raises(Exception, match="injected failure"):
        world.engine().run(Mode.INCREMENTAL)
    assert world.state.load("hubspotcrm") == before
    assert not world.metrics.results[-1].success

    world.engine().run(Mode.INCREMENTAL)
    assert "Acme Corp" in world.titles


def test_change_made_during_a_crawl_is_caught_by_the_next_run(world, monkeypatch):
    original = RestSource.list_all

    def list_all(self):
        yield from original(self)
        world.hub.create("deals", dealname="Created mid-crawl", hubspot_owner_id="1")

    monkeypatch.setattr(RestSource, "list_all", list_all)
    world.engine().run(Mode.FULL)
    assert "Created mid-crawl" not in world.titles
    world.engine().run(Mode.INCREMENTAL)
    assert "Created mid-crawl" in world.titles


# --- deletion guard -------------------------------------------------------------------------


def add_companies(world, count):
    for n in range(count):
        world.hub.create("companies", name=f"Company {n:03}", hubspot_owner_id="1")


def test_short_crawl_does_not_touch_the_index(world):
    add_companies(world, 50)
    world.engine().run(Mode.FULL)
    before = world.titles
    world.hub.truncate_lists_at = 10
    world.glean.calls.clear()

    with pytest.raises(GuardTripped, match="Nothing was uploaded"):
        world.engine().run(Mode.FULL)

    assert world.titles == before
    assert world.glean.calls == []
    assert world.metrics.results[-1].guard_tripped


def test_short_first_crawl_is_caught_by_the_sources_own_total(world):
    add_companies(world, 50)
    world.hub.truncate_lists_at = 10
    with pytest.raises(GuardTripped, match="source's own total"):
        world.engine().run(Mode.FULL)


def test_crawl_that_fails_part_way_does_not_touch_the_index(world, monkeypatch):
    world.engine().run(Mode.FULL)
    original = RestSource.list_all

    def list_all(self):
        yield next(original(self))
        raise ApiError(500, "GET", "/crm", "boom")

    monkeypatch.setattr(RestSource, "list_all", list_all)
    with pytest.raises(ApiError):
        world.engine().run(Mode.FULL)
    assert world.titles == ALL


def test_confirmed_mass_deletion_can_be_allowed(world):
    add_companies(world, 50)
    world.engine().run(Mode.FULL)
    for object_id in list(world.hub.objects["companies"])[:40]:
        world.hub.archive("companies", object_id)
    with pytest.raises(GuardTripped):
        world.engine().run(Mode.FULL)
    world.engine().run(Mode.FULL, allow_shrink=True)
    assert len(world.titles) == 14


def test_empty_crawl_is_refused_even_when_the_index_is_tiny(world):
    world.engine().run(Mode.FULL)
    for kind in world.hub.objects.values():
        kind.clear()
    with pytest.raises(GuardTripped, match="no documents"):
        world.engine().run(Mode.FULL)
    assert world.titles == ALL


def test_empty_owner_list_does_not_revoke_everyone(world):
    world.engine().run(Mode.FULL)
    world.hub.owners = []
    with pytest.raises(GuardTripped, match="no users"):
        world.engine().run(Mode.INCREMENTAL)
    assert world.visible_to("ana") == ["Acme", "Acme renewal"]


def test_unfinished_upload_from_a_crashed_run_is_discarded(world):
    world.engine().run(Mode.FULL)
    # Page 1 of the document upload succeeds, page 2 is rejected, leaving the upload open.
    original = world.glean.bulk
    calls = []

    def bulk(kind, body, items, apply):
        original(kind, body, items, apply)
        if kind == "documents":
            calls.append(body.upload_id)
            world.glean.failures = [(400, {})]

    world.glean.bulk = bulk
    with pytest.raises(Exception, match="injected failure"):
        world.engine().run(Mode.FULL)
    assert len(calls) == 1
    world.glean.bulk = original
    world.glean.failures = []

    world.engine().run(Mode.FULL)
    assert world.titles == ALL


# --- permissions ----------------------------------------------------------------------------


def test_people_see_only_what_their_crm_role_allows(world):
    world.engine().run(Mode.FULL)
    assert world.visible_to("ana") == ["Acme", "Acme renewal"]  # owner
    assert world.visible_to("cam") == ["Acme", "Acme renewal"]  # same team as the owner
    assert world.visible_to("ben") == ["Birch"]
    assert world.visible_to("root") == ALL  # configured admin
    assert world.visible_to("stranger") == []


def test_owners_extra_teams_get_no_access(world):
    world.hub.add_owner("1", "ana@example.com", ("10", True), ("20", False))
    world.engine().run(Mode.FULL)
    assert world.visible_to("ben") == ["Birch"]  # team 20 is only an extra team for Ana


def test_reassigning_a_record_moves_access(world):
    world.engine().run(Mode.FULL)
    world.hub.update("companies", world.acme, hubspot_owner_id="2")
    world.engine().run(Mode.INCREMENTAL)
    assert world.visible_to("ana") == ["Acme renewal"]
    assert world.visible_to("ben") == ["Acme", "Birch"]


def test_deactivated_owner_loses_access_on_the_next_incremental(world):
    world.engine().run(Mode.FULL)
    world.hub.remove_owner("1")
    assert world.engine().run(Mode.INCREMENTAL).mode == Mode.FULL
    assert world.visible_to("ana") == []
    assert world.visible_to("cam") == []  # the record no longer has an owner with a team
    assert "Acme" in world.visible_to("root")


def test_owner_changing_team_forces_a_full_crawl(world):
    """None of the owner's records are modified, so a plain incremental would miss this."""
    world.engine().run(Mode.FULL)
    world.hub.add_owner("1", "ana@example.com", ("20", True))
    assert world.engine().run(Mode.INCREMENTAL).mode == Mode.FULL
    assert world.visible_to("cam") == []
    assert world.visible_to("ben") == ["Acme", "Acme renewal", "Birch"]


def test_losing_an_extra_team_revokes_access_incrementally(world):
    world.hub.add_owner("2", "ben@example.com", ("20", True), ("10", False))
    world.engine().run(Mode.FULL)
    assert world.visible_to("ben") == ["Acme", "Acme renewal", "Birch"]
    world.hub.add_owner("2", "ben@example.com", ("20", True))
    assert world.engine().run(Mode.INCREMENTAL).mode == Mode.INCREMENTAL
    assert world.visible_to("ben") == ["Birch"]


def test_grant_to_an_unknown_group_blocks_the_upload(world, monkeypatch):
    bad = Permissions(groups=frozenset({"typo"}))
    monkeypatch.setattr(RestSource, "map_permissions", lambda *_: bad)
    with pytest.raises(QualityError, match=r"unknown_principal.*group:typo"):
        world.engine().run(Mode.FULL)
    assert world.titles == []


# --- API handling ---------------------------------------------------------------------------


def test_sync_survives_steady_rate_limiting_on_both_sides(world):
    add_companies(world, 250)
    world.hub.rate_limit_every = 3
    world.glean.failures = [(429, {"Retry-After": "0"})] * 2
    world.engine().run(Mode.FULL)
    assert len(world.titles) == 254
    assert world.hub.rejected > 0


def test_expired_token_is_refreshed_and_rotation_is_saved(world):
    world.engine().run(Mode.FULL)
    first = world.secrets.read()
    world.secrets.write(first | {"expires_at": "0"})
    world.engine().run(Mode.INCREMENTAL)
    second = world.secrets.read()
    assert second["access_token"] != first["access_token"]
    assert second["refresh_token"] == world.hub.refresh_token != first["refresh_token"]


def cap_searches_at(world, cap):
    """The same definition with a smaller cap, so that a test can reach it."""
    objects = tuple(
        replace(t, changes=replace(t.changes, cap=cap)) for t in world.definition.objects
    )
    world.definition = replace(world.definition, objects=objects)


def test_search_pages_past_the_result_cap_without_gaps(world, now):
    world.hub.search_cap = 5
    start = now + timedelta(minutes=1)
    expected = [
        # Pairs share a timestamp, so page boundaries fall between equal values.
        world.hub.create("deals", start + timedelta(seconds=n // 2), dealname=f"D{n}")
        for n in range(23)
    ]
    cap_searches_at(world, 5)
    found = [r.id for r in world.source().list_changed(start)]
    assert found == expected


def test_too_many_records_with_one_timestamp_falls_back_to_a_full_crawl(world, now):
    world.engine().run(Mode.FULL)
    world.hub.search_cap = 5
    stamp = now + timedelta(minutes=1)
    for n in range(8):
        world.hub.create("deals", stamp, dealname=f"Import {n}", hubspot_owner_id="1")
    cap_searches_at(world, 5)
    assert world.engine().run(Mode.INCREMENTAL).mode == Mode.FULL
    assert len(world.titles) == 12


# --- running --------------------------------------------------------------------------------


def test_overlapping_runs_are_refused_and_not_counted_as_failures(world):
    with run_lock(world.state, "hubspotcrm", 60), pytest.raises(LockHeld):
        world.engine().run(Mode.FULL)
    assert world.metrics.results == []
    world.engine().run(Mode.FULL)


def test_webhook_refresh_reads_current_state(world):
    world.engine(EngineConfig()).run(Mode.FULL)
    world.hub.update("companies", world.acme, name="Acme Corp")
    world.hub.archive("companies", world.birch)
    events = [("companies", world.birch), ("companies", world.acme), ("companies", world.birch)]
    result = world.engine().refresh(events)
    assert (result.indexed, result.deleted) == (1, 1)
    world.engine().refresh(events)  # a duplicate delivery changes nothing
    assert world.titles == ["Acme Corp", "Acme renewal", "Unassigned"]
