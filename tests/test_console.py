from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from connector_console.server import Console, create_app


class Page:
    """Talks to one source, and flattens the state to that source plus the people."""

    def __init__(self, client: TestClient, source: str) -> None:
        self.client, self.source = client, source

    def request(self, method, path, **kwargs):
        shared = path in ("/", "/api/state", "/api/reset")
        address = path if shared else path.replace("/api", f"/api/sources/{self.source}", 1)
        return self.client.request(method, address, **kwargs)

    def __getattr__(self, method):
        return lambda path, **kwargs: self.request(method.upper(), path, **kwargs)


@pytest.fixture
def console():
    console = Console()
    yield TestClient(create_app(console), base_url="http://localhost")
    console.world.close()


@pytest.fixture
def api(console):
    return Page(console, "hubspot")


@pytest.fixture
def desk(console):
    return Page(console, "zendesk")


def ok(response) -> dict:
    assert response.status_code == 200, response.text
    body = response.json()
    source = re.search(r"/sources/(\w+)", str(response.request.url))
    if "sources" in body:
        body |= body["sources"][source[1] if source else "hubspot"]
    return body


def sync(api, mode="incremental", **options) -> dict:
    return ok(api.post("/api/sync", json={"mode": mode, **options}))


def record(state, title):
    return next(r for r in state["records"] if r["title"] == title)


def seen_by(state, name) -> dict[str, str]:
    person = next(p for p in state["people"] if p["name"] == name)
    return {d["title"]: d["reason"] for d in person["sees"]}


def test_page_loads_for_local_addresses_only(api):
    assert "Connector console" in api.get("/").text
    assert api.get("/", headers={"Host": "evil.example"}).status_code == 400


def test_first_sync_indexes_everything_and_explains_access(api):
    state = ok(api.get("/api/state"))
    assert {r["status"] for r in state["records"]} == {"not_indexed"}
    state = sync(api)
    assert {r["status"] for r in state["records"]} == {"synced"}
    assert seen_by(state, "Ana")["Alpine Outfitters"] == "Owner"
    assert seen_by(state, "Cam")["Alpine Outfitters"] == "West team"
    assert seen_by(state, "Riley")["Alpine Outfitters"] == "Administrator"
    assert "Alpine Outfitters" not in seen_by(state, "Ben")


def test_edits_show_as_pending_until_synced(api):
    state = sync(api)
    alpine, creek = record(state, "Alpine Outfitters"), record(state, "Dry Creek Brewing")
    api.patch(f"/api/records/companies/{alpine['id']}", json={"owner": "2"})
    state = ok(api.delete(f"/api/records/companies/{creek['id']}"))
    assert record(state, "Alpine Outfitters")["status"] == "outdated"
    assert record(state, "Dry Creek Brewing")["status"] == "still_indexed"

    state = sync(api)
    assert record(state, "Alpine Outfitters")["status"] == "synced"
    assert "Alpine Outfitters" in seen_by(state, "Ben")
    assert "Dry Creek Brewing" not in [r["title"] for r in state["records"]]


def test_lost_data_trips_the_guard_until_allowed(api):
    sync(api)
    api.patch("/api/settings", json={"losing_data": True})
    state = sync(api, "full")
    assert state["runs"][0]["guard_tripped"]
    assert (state["succeeded"], state["scheduled"], state["indexed"]) == (1, 2, 17)
    assert sync(api, "full", allow_shrink=True)["indexed"] == 4


def test_webhooks_apply_an_edit_at_once(api):
    sync(api)
    api.patch("/api/settings", json={"webhooks": True})
    state = ok(api.post("/api/records", json={"kind": "deals", "title": "New", "owner": "2"}))
    assert state["runs"][0]["mode"] == "webhook"
    assert state["scheduled"] == 1  # webhooks do not count towards the success rate
    assert "New" in seen_by(state, "Ben")


def test_syncs_never_count_as_webhooks(api):
    api.patch("/api/settings", json={"webhooks": True})
    assert not ok(api.get("/api/state"))["synced"]
    sync(api)
    state = sync(api, "full")
    assert state["synced"]
    assert [r["mode"] for r in state["runs"]] == ["full", "full"]


def test_sample_edit_sends_one_webhook(api):
    sync(api)
    state = ok(api.post("/api/sample-edit"))
    assert len(state["runs"]) == 1  # webhooks are off, so the edit waits in HubSpot
    api.patch("/api/settings", json={"webhooks": True})
    state = ok(api.post("/api/sample-edit"))
    assert state["runs"][0]["mode"] == "webhook"
    (change,) = load(api, state)["documents"]
    assert change["action"] == "updated"
    assert "Amount: 48000" in change["previous"]["body"]["textContent"]
    assert "Amount: 50000" in change["glean"]["body"]["textContent"]

    for deal in [r for r in state["records"] if r["kind"] == "deals"]:
        api.delete(f"/api/records/deals/{deal['id']}")
    assert api.post("/api/sample-edit").status_code == 409


def test_team_change_moves_access(api):
    sync(api)
    api.put("/api/people/3/team", json={"team": "20"})
    state = sync(api)
    assert state["runs"][0]["mode"] == "full"
    assert "Alpine Outfitters" not in seen_by(state, "Cam")


def test_runs_report_the_requests_the_diagram_shows(api):
    first = sync(api)["runs"][0]
    assert (first["requested"], first["mode"]) == ("incremental", "full")
    assert first["source_requests"] > 0
    assert first["glean_requests"] > 0
    assert first["retried"] == 0

    api.patch("/api/settings", json={"rate_limited": True})
    assert sync(api)["runs"][0]["retried"] > 0

    api.patch("/api/settings", json={"rate_limited": False, "losing_data": True})
    stopped = sync(api, "full")["runs"][0]
    assert stopped["source_requests"] > 0
    assert stopped["glean_requests"] == 0


def load(api, state) -> dict:
    return ok(api.get(f"/api/runs/{state['runs'][0]['id']}/data"))


def actions(data) -> dict[str, str]:
    return {d["title"]: d["action"] for d in data["documents"]}


def test_viewer_shows_what_a_load_added_and_how_it_was_mapped(api):
    data = load(api, sync(api))
    assert set(actions(data).values()) == {"added"}
    alpine = next(d for d in data["documents"] if d["title"] == "Alpine Outfitters")
    assert alpine["source"]["properties"]["city"] == "Boulder"
    assert "City: Boulder" in alpine["glean"]["body"]["textContent"]
    assert alpine["glean"]["permissions"]["allowedGroups"] == ["crm-admins", "team-10"]
    assert {g["name"]: g["members"] for g in data["groups"]}["team-10"] == ["1", "3"]


def test_viewer_separates_updates_removals_and_resends(api):
    state = sync(api)
    alpine, creek = record(state, "Alpine Outfitters"), record(state, "Dry Creek Brewing")
    api.patch(f"/api/records/companies/{alpine['id']}", json={"title": "Alpine Co"})
    api.delete(f"/api/records/companies/{creek['id']}")
    data = load(api, sync(api))
    assert actions(data) == {"Alpine Co": "updated", "Dry Creek Brewing": "removed"}
    updated = next(d for d in data["documents"] if d["action"] == "updated")
    assert updated["previous"]["title"] == "Alpine Outfitters"

    crawled = actions(load(api, sync(api, "full")))
    assert len(crawled) == 16
    assert set(crawled.values()) == {"resent"}


def test_viewer_is_empty_when_the_guard_stops_a_load(api):
    sync(api)
    api.patch("/api/settings", json={"losing_data": True})
    data = load(api, sync(api, "full"))
    assert data["documents"] == []
    assert not data["groups_sent"]


def test_viewer_shows_people_changing_groups(api):
    sync(api)
    api.put("/api/people/3/team", json={"team": "20"})
    groups = {g["name"]: g for g in load(api, sync(api))["groups"]}
    assert groups["team-10"]["left"] == ["3"]
    assert groups["team-20"]["joined"] == ["3"]
    assert api.get("/api/runs/999/data").status_code == 404


def test_reset_and_bad_input(api):
    sync(api)
    assert ok(api.post("/api/reset"))["indexed"] == 0
    assert api.delete("/api/records/deals/999").status_code == 404
    bad = {"kind": "deals", "title": "x", "owner": "404"}
    assert api.post("/api/records", json=bad).status_code == 422


# --- a second source ------------------------------------------------------------------------------


def test_second_source_runs_through_the_same_page(desk):
    state = sync(desk)
    assert {r["status"] for r in state["records"]} == {"synced"}
    assert (state["indexed"], state["runs"][0]["mode"]) == (10, "full")
    assert seen_by(state, "Ana")["Dry Creek Brewing: refund for duplicate charge"] == "Assignee"
    assert (
        seen_by(state, "Cam")["Dry Creek Brewing: refund for duplicate charge"] == "Billing group"
    )
    assert seen_by(state, "Riley")["Spam report, not yet routed"] == "Administrator"
    assert "Canyon Freight: export times out" not in seen_by(state, "Ana")


def test_one_search_spans_both_sources(api, desk):
    sync(api)
    state = sync(desk)
    ana = next(p for p in state["people"] if p["name"] == "Ana")
    alpine = [(d["source"], d["type"]) for d in ana["sees"] if d["title"].startswith("Alpine")]
    assert sorted(alpine) == [("hubspot", "company"), ("hubspot", "deal"), ("zendesk", "ticket")]


def test_sources_do_not_affect_each_other(api, desk):
    sync(api)
    desk.patch("/api/settings", json={"losing_data": True, "webhooks": True})
    state = sync(api, "full")
    assert state["succeeded"] == state["scheduled"] == 2
    assert not state["settings"]["webhooks"]
    assert state["sources"]["zendesk"]["runs"] == []


def test_second_source_edits_webhooks_and_guard(desk):
    state = sync(desk)
    desk.patch("/api/settings", json={"webhooks": True})
    state = ok(desk.post("/api/sample-edit"))
    (change,) = load(desk, state)["documents"]
    assert (state["runs"][0]["mode"], change["action"]) == ("webhook", "updated")
    assert change["source"]["priority"] == "urgent"

    state = ok(desk.post("/api/records", json={"kind": "tickets", "title": "New", "owner": "2"}))
    assert seen_by(state, "Ben")["New"] == "Assignee"
    ticket = record(state, "New")
    state = ok(desk.patch(f"/api/records/tickets/{ticket['id']}", json={"owner": "1"}))
    assert "New" not in seen_by(state, "Ben")
    state = ok(desk.patch(f"/api/records/tickets/{ticket['id']}", json={"owner": ""}))
    assert seen_by(state, "Ana")["New"] == "Billing group"
    state = ok(desk.delete(f"/api/records/tickets/{ticket['id']}"))
    assert "New" not in [r["title"] for r in state["records"]]

    desk.patch("/api/settings", json={"losing_data": True, "rate_limited": True})
    stopped = sync(desk, "full")["runs"][0]
    assert stopped["guard_tripped"]
    assert stopped["retried"] > 0


def test_group_change_in_the_second_source_needs_no_crawl(desk):
    sync(desk)
    desk.put("/api/people/1/team", json={"team": "40"})
    state = sync(desk)
    assert (state["runs"][0]["mode"], state["runs"][0]["indexed"]) == ("incremental", 0)
    assert "Canyon Freight: export times out" in seen_by(state, "Ana")


def test_looking_at_the_page_costs_the_source_nothing(api):
    before = ok(api.get("/api/state"))
    assert before["runs"] == []
    first = sync(api)["runs"][0]["source_requests"]
    for _ in range(3):
        api.get("/api/state")
    api.post("/api/reset")
    assert sync(api)["runs"][0]["source_requests"] == first


def test_bad_addresses_are_refused(console, desk):
    assert console.post("/api/sources/nope/sync", json={"mode": "full"}).status_code == 404
    bad = {"kind": "deals", "title": "x"}
    assert desk.post("/api/records", json=bad).status_code == 422
    assert desk.put("/api/people/1/team", json={"team": "10"}).status_code == 422


def test_page_compares_shared_code_with_each_sources_own(api):
    for source in ok(api.get("/api/state"))["sources"].values():
        assert 0 < source["code"]["own"] < source["code"]["shared"]
