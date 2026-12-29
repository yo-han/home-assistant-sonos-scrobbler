"""Change duplicate checks through Home Assistant with a real ledger and server."""

from dataclasses import replace

import pytest
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util

from custom_components.personal_sonos_scrobbler.const import (
    CONF_DELIVERY_EPOCH,
    CONF_ENTITY_REGISTRY_IDS,
    CONF_SCROBBLING_SINCE,
)
from custom_components.personal_sonos_scrobbler.controls import Feature
from custom_components.personal_sonos_scrobbler.delivery import DeliveryStatus
from tests.delivery_harness import (
    RECENT,
    SCROBBLE,
    STARTED,
    Pilot,
    accepted,
    held_commit,
    history,
    row,
)
from tests.helpers import Room, choose, start_options
from tests.lastfm_server import Reply, json_reply
from tests.outbox_support import META, OTHER_ACCOUNT, qualified, write


async def set_local(pilot: Pilot, enabled: bool) -> None:
    menu = await start_options(pilot.hass, pilot.entry)
    form = await choose(pilot.hass, menu, "duplicate_checks")
    assert form["type"] is FlowResultType.FORM
    result = await pilot.hass.config_entries.options.async_configure(
        form["flow_id"], {"local_only": enabled}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "duplicate_checks_saved"


def methods(pilot: Pilot) -> list[str]:
    return [request.form["method"] for request in pilot.server.requests]


async def test_opt_in_preserves_a_legacy_hold_across_restart(pilot: Pilot) -> None:
    await pilot.linked()
    before = pilot.entry.data
    pilot.server.requests.clear()
    # A generic 403 produces the same hold that 0.8.2 stored for error 33.
    pilot.server.queue(RECENT, Reply(status=403))
    await pilot.accept_now()
    await pilot.reach(
        lambda: pilot.service.status.status is DeliveryStatus.WAITING_GRACE
    )
    await pilot.past_grace(800)
    # A worker already rechecking a wake can schedule a one-second timer
    # after the jump. Keep the HA clock moving until the read commits.
    await pilot.reach(lambda: pilot.state() == "held", tick=1, within=30)
    assert pilot.column("reason") == "http_status"
    assert pilot.column("attempts") == 0
    retry_at = pilot.column("not_before")
    deadline = pilot.column("deadline")
    assert retry_at > STARTED + 800

    pilot.server.queue(SCROBBLE, accepted())
    await set_local(pilot, True)
    await pilot.restart()
    for key in (CONF_SCROBBLING_SINCE, CONF_ENTITY_REGISTRY_IDS):
        assert pilot.entry.data[key] == before[key]
    assert pilot.is_on(Feature.NOW_PLAYING)
    assert pilot.is_on(Feature.SCROBBLING)
    assert pilot.column("not_before") == retry_at
    assert pilot.column("deadline") == deadline
    await pilot.reach(lambda: pilot.service.status.status is DeliveryStatus.RETRYING)
    await pilot.past_grace(retry_at - dt_util.utcnow().timestamp() - 1)
    assert methods(pilot) == [RECENT]

    await pilot.advance(1)
    await pilot.reach(lambda: pilot.service.status.sent_total == 1, tick=1, within=30)
    assert methods(pilot) == [RECENT, SCROBBLE]
    form = pilot.server.calls(SCROBBLE)[0].form
    assert set(form) == {
        "method",
        "artist",
        "track",
        "timestamp",
        "album",
        "duration",
        "api_key",
        "sk",
        "api_sig",
        "format",
    }
    assert form["timestamp"] == str(STARTED)
    assert form["artist"] == META.artist
    assert form["track"] == META.title
    assert form["album"] == META.album
    assert form["duration"] == "200"
    assert pilot.rows("SELECT state, attempts, artist, title, album FROM plays") == [
        ("sent", 1, "", "", None)
    ]


async def test_mid_track_change_keeps_group_credit_grace_and_now_playing(
    pilot: Pilot, room: Room, hall: Room
) -> None:
    group = (room, hall)
    for speaker in group:
        speaker.play(state="paused", members=group)
    await pilot.linked()
    pilot.server.requests.clear()
    for speaker in group:
        speaker.play(members=group)
    await pilot.reach(lambda: len(pilot.server.requests) == 1)
    for _ in range(4):
        await pilot.advance(15)

    await set_local(pilot, True)
    for seconds in (15, 15, 9):
        await pilot.advance(seconds)
    # The group has played 99 of the 100 seconds needed for a 200-second song.
    assert pilot.rows("SELECT COUNT(*) FROM plays") == [(0,)]
    await pilot.advance(1)
    await pilot.reach(
        lambda: pilot.service.status.status is DeliveryStatus.WAITING_GRACE
    )
    assert pilot.service.status.pending_count == 1
    assert pilot.rows("SELECT started_at, not_before FROM plays") == [
        (STARTED, STARTED + 700)
    ]
    pilot.server.queue(SCROBBLE, accepted())
    await pilot.past_grace(599)
    assert methods(pilot) == ["track.updateNowPlaying"]
    await pilot.advance(1)
    await pilot.reach(lambda: pilot.service.status.sent_total == 1, tick=1, within=30)
    assert methods(pilot) == ["track.updateNowPlaying", SCROBBLE]


async def test_opt_in_only_dispatches_eligible_pending_rows(pilot: Pilot) -> None:
    await pilot.linked()
    pilot.server.requests.clear()
    await pilot.accept_now("parked")
    await pilot.advance(300)
    await pilot.press(Feature.SCROBBLING, "turn_off")
    await pilot.press(Feature.SCROBBLING, "turn_on")
    await pilot.accept_now("stale", start=300)
    await pilot.advance(300)
    await pilot.accept_now("foreign", start=600)
    await pilot.advance(300)
    await pilot.accept_now("current", start=900)
    # Shorten one deadline and model a restored queue with a second account.
    write(pilot.path, "UPDATE plays SET deadline = ? WHERE id = 'stale'", STARTED + 950)
    write(
        pilot.path,
        "UPDATE plays SET account_hash = ? WHERE id = 'foreign'",
        OTHER_ACCOUNT,
    )
    assert pilot.rows("SELECT COUNT(*) FROM plays WHERE state = 'pending'") == [(4,)]

    pilot.server.queue(SCROBBLE, accepted(STARTED + 900))
    await set_local(pilot, True)
    await pilot.past_grace()
    await pilot.reach(lambda: pilot.state("current") == "sent", tick=1, within=30)
    assert methods(pilot) == [SCROBBLE]
    assert pilot.rows("SELECT id, state, attempts FROM plays ORDER BY started_at") == [
        ("parked", "pending", 0),
        ("stale", "expired", 0),
        ("foreign", "discarded", 0),
        ("current", "sent", 1),
    ]


async def test_change_during_a_read_discards_its_late_result(pilot: Pilot) -> None:
    await pilot.linked()
    pilot.server.requests.clear()
    await pilot.accept_now()
    pilot.server.queue(RECENT, replace(history(row()), delay=30))
    pilot.server.queue(SCROBBLE, accepted())
    await pilot.reach(
        lambda: pilot.service.status.status is DeliveryStatus.WAITING_GRACE
    )
    await pilot.past_grace()
    await pilot.reach(lambda: pilot.reads() == 1, tick=1, within=30)

    assert methods(pilot) == [RECENT]
    await set_local(pilot, True)
    await pilot.reach(lambda: pilot.state() == "sent", tick=1, within=30)
    assert methods(pilot) == [RECENT, SCROBBLE]

    await set_local(pilot, False)
    await pilot.accept_now("repeat", start=801)
    pilot.server.queue(RECENT, history(row(STARTED + 801)))
    await pilot.past_grace()
    await pilot.reach(lambda: pilot.state("repeat") == "duplicate", tick=1, within=30)
    assert methods(pilot) == [RECENT, SCROBBLE, RECENT]


async def test_change_during_a_post_preserves_uncertainty_without_blocking(
    pilot: Pilot,
) -> None:
    await pilot.linked()
    pilot.server.requests.clear()
    await pilot.accept_now()
    await pilot.advance(300)
    await pilot.accept_now("repeat", start=300)
    pilot.server.queue(RECENT, history())
    pilot.server.queue(
        SCROBBLE, replace(accepted(), store=True, delay=30), accepted(STARTED + 300)
    )
    await pilot.past_grace(500)
    await pilot.reach(lambda: len(pilot.server.history) == 1, tick=1, within=30)
    assert pilot.state() == "in_flight"

    await set_local(pilot, True)
    await pilot.reach(lambda: pilot.state() == "uncertain")
    await pilot.restart()
    # Re-observing the same occurrence or an overlapping copy earns no second row.
    await pilot.accept_now()
    await pilot.accept_now("overlap", start=5)
    assert pilot.rows("SELECT COUNT(*) FROM plays") == [(2,)]
    await pilot.past_grace(300)
    await pilot.reach(lambda: pilot.service.status.sent_total == 1, tick=1, within=30)
    assert pilot.state("repeat") == "sent"
    assert pilot.service.status.status is DeliveryStatus.UNCERTAIN
    assert pilot.service.status.uncertain_count == 1
    assert methods(pilot) == [RECENT, SCROBBLE, SCROBBLE]
    assert [call.form["timestamp"] for call in pilot.server.calls(SCROBBLE)] == [
        str(STARTED),
        str(STARTED + 300),
    ]

    pilot.server.queue(RECENT, history(row()))
    await set_local(pilot, False)
    await pilot.reach(lambda: pilot.service.status.sent_total == 2, tick=1, within=50)
    assert pilot.state() == "sent"
    assert pilot.service.status.uncertain_count == 0
    assert methods(pilot) == [RECENT, SCROBBLE, SCROBBLE, RECENT]


@pytest.mark.parametrize(("code", "stop"), [(9, "auth_required"), (29, "rate_limited")])
async def test_mode_change_during_retry_commit_keeps_the_shared_stop(
    pilot: Pilot, monkeypatch: pytest.MonkeyPatch, code: int, stop: str
) -> None:
    await pilot.linked()
    pilot.server.requests.clear()
    await pilot.accept_now()
    await pilot.accept_now("next", start=300)
    pilot.server.queue(RECENT, history())
    pilot.server.queue(SCROBBLE, json_reply({"error": code}), accepted(STARTED + 300))
    epoch = pilot.entry.data[CONF_DELIVERY_EPOCH]

    with held_commit(monkeypatch, "UPDATE plays SET state = 'pending'") as hold:
        await pilot.past_grace(1100)
        await pilot.reach(hold.reached.is_set, tick=1, within=30)
        changing = pilot.hass.async_create_task(set_local(pilot, True))
        await pilot.reach(lambda: pilot.entry.data[CONF_DELIVERY_EPOCH] != epoch)
        hold.release.set()
        await changing

    # Both plays are due. The second must respect the first one's rejection,
    # even when the worker that received it was cancelled during the commit.
    for restart in (False, True):
        if restart:
            await pilot.restart()
        await pilot.reach(
            lambda: pilot.posts() > 1 or pilot.service.status.error_code == stop,
            tick=1,
            within=30,
        )
        assert methods(pilot) == [RECENT, SCROBBLE]
        assert pilot.service.status.error_code == stop
        assert pilot.rows("SELECT state, attempts FROM plays ORDER BY started_at") == [
            ("pending", 1),
            ("pending", 0),
        ]


async def test_opt_in_keeps_a_qualified_play_still_waiting_to_enqueue(
    pilot: Pilot,
) -> None:
    await pilot.linked()
    menu = await start_options(pilot.hass, pilot.entry)
    form = await choose(pilot.hass, menu, "duplicate_checks")
    # Both events reach the loop in the same turn, before the queued producer runs.
    pilot.accept(qualified())
    result = await pilot.hass.config_entries.options.async_configure(
        form["flow_id"], {"local_only": True}
    )
    assert result["reason"] == "duplicate_checks_saved"
    await pilot.quiet()
    assert pilot.state() == "pending"
    pilot.server.queue(SCROBBLE, accepted())
    await pilot.past_grace()
    await pilot.reach(lambda: pilot.state() == "sent", tick=1, within=30)
    assert (pilot.reads(), pilot.posts()) == (0, 1)
