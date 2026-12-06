import importlib.util
from pathlib import Path
from types import SimpleNamespace

from test_core import core

ROOT = Path(__file__).parents[3] / "plugins.v3/fnmusicplaylistsync"
spec = importlib.util.spec_from_file_location("fnm_v2_retirement", ROOT / "retirement.py")
retirement = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retirement)

HOUR = 3600
DAY = 86400
NOW = 1_750_000_000.0


def _album_state(status="subscribed", sid=101, synced_at=NOW - 15 * HOUR, track_statuses=("subscribed", "subscribed")):
    tracks = {}
    mids = []
    for idx, st in enumerate(track_statuses, 1):
        mid = f"m{idx}"
        mids.append(mid)
        tracks[mid] = {
            "present": True,
            "status": st,
            "subscription_id": sid if st == "subscribed" else None,
            "song": {"mid": mid, "title": f"Song {idx}", "artists": ["周杰伦"], "album": "魔杰座"},
        }
    return {
        "tracks": tracks,
        "albums": {
            "周杰伦::魔杰座": {
                "key": "周杰伦::魔杰座",
                "media_source": "qqmusic",
                "media_id": "album:alb1",
                "album": "魔杰座",
                "artist": "周杰伦",
                "artists": ["周杰伦"],
                "track_mids": mids,
                "present": True,
                "status": status,
                "subscription_id": sid,
                "synced_at": synced_at,
                "first_seen": synced_at,
            }
        },
    }


def test_compute_subscribe_budget_bounds_active_and_batch():
    assert retirement.compute_subscribe_budget(0, 40, 20) == 20
    assert retirement.compute_subscribe_budget(35, 40, 20) == 5
    assert retirement.compute_subscribe_budget(40, 40, 20) == 0
    assert retirement.compute_subscribe_budget(45, 40, 20) == 0
    assert retirement.compute_subscribe_budget(10, 0, 15) == 15
    assert retirement.compute_subscribe_budget(10, 30, 0) == 20


def test_retire_unfound_album_after_give_up_hours_deletes_sub_and_mirrors_tracks():
    state = _album_state(synced_at=NOW - 13 * HOUR)
    deleted = []
    sub = SimpleNamespace(id=101, media_source="qqmusic", media_id="album:alb1", music_type="album", best_version=0, last_search="2026-12-05T12:00:00+00:00")
    res = retirement.retire_unfound_albums(
        state,
        now=NOW,
        give_up_hours=12,
        get_subscription=lambda sid: sub if sid == 101 else None,
        delete_subscription=lambda sid: deleted.append(sid),
        has_active_download=lambda *_: False,
        save=lambda _: None,
    )
    assert res == {"retired": 1, "completed": 0, "active": 0}
    assert deleted == [101]
    assert state["albums"]["周杰伦::魔杰座"]["status"] == "not_found"
    assert state["albums"]["周杰伦::魔杰座"]["subscription_id"] is None
    assert all(t["status"] == "not_found" for t in state["tracks"].values())


def test_retire_protects_unsearched_in_flight_and_foreign_subscriptions():
    # Unsearched (last_search=None)
    state1 = _album_state(synced_at=NOW - 24 * HOUR)
    sub_unsearched = SimpleNamespace(id=101, media_source="qqmusic", media_id="album:alb1", music_type="album", best_version=0, last_search=None)
    assert retirement.retire_unfound_albums(
        state1, now=NOW, give_up_hours=12,
        get_subscription=lambda _: sub_unsearched, delete_subscription=lambda _: None,
        has_active_download=lambda *_: False, save=lambda _: None,
    )["retired"] == 0

    # Active download in flight
    state2 = _album_state(synced_at=NOW - 24 * HOUR)
    sub_dl = SimpleNamespace(id=101, media_source="qqmusic", media_id="album:alb1", music_type="album", best_version=0, last_search="2026-12-05")
    assert retirement.retire_unfound_albums(
        state2, now=NOW, give_up_hours=12,
        get_subscription=lambda _: sub_dl, delete_subscription=lambda _: None,
        has_active_download=lambda *_: True, save=lambda _: None,
    )["retired"] == 0

    # Foreign subscription (musicbrainz or best_version=1)
    state3 = _album_state(synced_at=NOW - 24 * HOUR)
    sub_foreign = SimpleNamespace(id=101, media_source="musicbrainz", media_id="mb-1", music_type="album", best_version=0, last_search="2026-12-05")
    assert retirement.retire_unfound_albums(
        state3, now=NOW, give_up_hours=12,
        get_subscription=lambda _: sub_foreign, delete_subscription=lambda _: None,
        has_active_download=lambda *_: False, save=lambda _: None,
    )["retired"] == 0


def test_album_completes_and_deletes_sub_once_all_playlist_tracks_in_library():
    state = _album_state(synced_at=NOW - 1 * HOUR, track_statuses=("library", "library"))
    deleted = []
    sub = SimpleNamespace(id=101, media_source="qqmusic", media_id="album:alb1", music_type="album", best_version=0, last_search=None)
    res = retirement.retire_unfound_albums(
        state, now=NOW, give_up_hours=12,
        get_subscription=lambda _: sub, delete_subscription=lambda sid: deleted.append(sid),
        has_active_download=lambda *_: False, save=lambda _: None,
    )
    assert res == {"retired": 0, "completed": 1, "active": 0}
    assert deleted == [101]
    assert state["albums"]["周杰伦::魔杰座"]["status"] == "library"


def test_reopen_not_found_albums_respects_cooldown_and_force():
    state = _album_state(status="not_found", sid=None, track_statuses=("not_found", "library"))
    state["albums"]["周杰伦::魔杰座"]["not_found_at"] = NOW - 5 * DAY
    assert retirement.reopen_not_found_albums(state, now=NOW, cooldown_days=7, force=False) == 0
    assert retirement.reopen_not_found_albums(state, now=NOW, cooldown_days=3, force=False) == 1
    assert state["albums"]["周杰伦::魔杰座"]["status"] == "pending"
    assert state["tracks"]["m1"]["status"] == "pending"
    assert state["tracks"]["m2"]["status"] == "library"


def test_non_blocking_immediate_retirement_when_mp_search_finished_empty():
    # Real MP SubscriptionSnapshot has state="R" and NO last_search attribute.
    # Even only 60s after creation (well below give_up_hours=2), once MP transitions N->R
    # and the search task is terminal ("completed" / "failed"), it retires immediately!
    state = _album_state(synced_at=NOW - 60)
    deleted = []
    sub = SimpleNamespace(id=101, media_source="qqmusic", media_id="album:alb1", music_type="album", best_version=0, state="R")
    res = retirement.retire_unfound_albums(
        state,
        now=NOW,
        give_up_hours=2,
        get_subscription=lambda sid: sub if sid == 101 else None,
        delete_subscription=lambda sid: deleted.append(sid),
        has_active_download=lambda *_: False,
        get_search_task_state=lambda sid: "completed" if sid == 101 else None,
        save=lambda _: None,
    )
    assert res == {"retired": 1, "completed": 0, "active": 0}
    assert deleted == [101]
    assert state["albums"]["周杰伦::魔杰座"]["status"] == "not_found"


def test_non_blocking_waits_while_mp_search_task_is_queued_or_state_n_until_fallback_timeout():
    # While task is still queued (e.g. retrying deferred site) and elapsed < give_up_hours, DO NOT retire.
    state = _album_state(synced_at=NOW - 300)
    sub_r_queued = SimpleNamespace(id=101, media_source="qqmusic", media_id="album:alb1", music_type="album", best_version=0, state="R")
    res1 = retirement.retire_unfound_albums(
        state,
        now=NOW,
        give_up_hours=2,
        get_subscription=lambda _: sub_r_queued,
        delete_subscription=lambda _: None,
        has_active_download=lambda *_: False,
        get_search_task_state=lambda _: "queued",
        save=lambda _: None,
    )
    assert res1 == {"retired": 0, "completed": 0, "active": 1}

    # Once elapsed >= give_up_hours, even a stuck queued task retires via safety fallback (no last_search needed!).
    state_stuck = _album_state(synced_at=NOW - 3 * HOUR)
    deleted = []
    res2 = retirement.retire_unfound_albums(
        state_stuck,
        now=NOW,
        give_up_hours=2,
        get_subscription=lambda _: sub_r_queued,
        delete_subscription=lambda sid: deleted.append(sid),
        has_active_download=lambda *_: False,
        get_search_task_state=lambda _: "queued",
        save=lambda _: None,
    )
    assert res2 == {"retired": 1, "completed": 0, "active": 0}
    assert deleted == [101]


def test_retire_preserves_album_in_mp_history_waiting_for_feiniu_scan():
    # MP completed subscription and moved it to subscribehistory (so get_subscription returns None)
    state = _album_state(synced_at=NOW - 3 * HOUR)
    res = retirement.retire_unfound_albums(
        state,
        now=NOW,
        give_up_hours=2,
        get_subscription=lambda _: None,
        delete_subscription=lambda _: None,
        has_active_download=lambda *_: False,
        is_in_history=lambda _gkey, _alb: True,
        save=lambda _: None,
    )
    assert res == {"retired": 0, "completed": 0, "active": 1}
    assert state["albums"]["周杰伦::魔杰座"]["status"] == "subscribed"
