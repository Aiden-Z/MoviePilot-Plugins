import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

from test_core import core
from test_lifecycle import lifecycle

ROOT = Path(__file__).parents[3] / "plugins.v3/qqmusicplaylistsync"


def load_retirement():
    spec = importlib.util.spec_from_file_location("app.plugins.qqmusicplaylistsync.retirement", ROOT / "retirement.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


DAY = 86400
NOW = 200 * DAY


def _track(mid, *, status="subscribed", subscription_id=101, synced_at=None, first_seen=None,
           cache_pending=False, present=True, attempts=1, not_found_at=None):
    item = {
        "status": status,
        "present": present,
        "attempts": attempts,
        "first_seen": NOW - 5 * DAY if first_seen is None else first_seen,
        "subscription_id": subscription_id,
        "search_pending": status == "subscribed",
        "error": "old error" if status == "subscribed" else "",
        "song": {"mid": mid, "title": f"Song {mid}", "artists": ["Singer"]},
    }
    if synced_at is not None:
        item["synced_at"] = synced_at
    if cache_pending:
        item["cache_pending"] = True
    if not_found_at is not None:
        item["not_found_at"] = not_found_at
    return item


def test_compute_subscribe_budget_respects_active_cap_and_batch_limit():
    retirement = load_retirement()
    assert retirement.compute_subscribe_budget(active_count=18, max_active=20, batch_limit=10) == 2
    assert retirement.compute_subscribe_budget(active_count=20, max_active=20, batch_limit=10) == 0
    assert retirement.compute_subscribe_budget(active_count=25, max_active=20, batch_limit=10) == 0
    assert retirement.compute_subscribe_budget(active_count=0, max_active=20, batch_limit=10) == 10
    assert retirement.compute_subscribe_budget(active_count=5, max_active=0, batch_limit=10) == 10
    assert retirement.compute_subscribe_budget(active_count=15, max_active=20, batch_limit=0) == 5
    assert retirement.compute_subscribe_budget(active_count=5, max_active=0, batch_limit=0) == 0


def test_retire_unfound_after_give_up_days_deletes_mp_sub_and_marks_not_found():
    retirement = load_retirement()
    state = {
        "tracks": {
            "mid1": _track("mid1", subscription_id=101, synced_at=NOW - 4 * DAY),
            "mid2": _track("mid2", subscription_id=102, synced_at=None, first_seen=NOW - 4 * DAY),
            "mid3": _track("mid3", subscription_id=103, synced_at=NOW - 2 * DAY),
        }
    }
    subs = {
        101: SimpleNamespace(id=101, last_search="2026-12-01 12:00:00", state="R"),
        102: {"id": 102, "last_search": "2026-12-01 12:00:00", "state": "R"},
        103: SimpleNamespace(id=103, last_search="2026-12-03 12:00:00", state="R"),
    }
    deleted_ids = []
    saves = []

    res = retirement.retire_unfound_subscriptions(
        state,
        now=NOW,
        give_up_days=3,
        get_subscription=lambda sid: subs.get(sid),
        delete_subscription=lambda sid: deleted_ids.append(sid),
        has_active_download=lambda mid, item, sub: False,
        in_library=lambda song: None,
        save=lambda s: saves.append(len(s["tracks"])),
    )

    assert res == {"retired": 2, "completed": 0, "active": 1}
    assert deleted_ids == [101, 102]
    assert len(saves) == 2
    for mid in ("mid1", "mid2"):
        assert state["tracks"][mid]["status"] == "not_found"
        assert state["tracks"][mid]["subscription_id"] is None
        assert state["tracks"][mid]["not_found_at"] == NOW
        assert state["tracks"][mid]["search_pending"] is False
        assert state["tracks"][mid]["error"] == ""
    assert state["tracks"]["mid3"]["status"] == "subscribed"
    assert state["tracks"]["mid3"]["subscription_id"] == 103


def test_retire_skips_when_download_is_in_flight_or_not_yet_searched():
    retirement = load_retirement()
    state = {
        "tracks": {
            "in_flight": _track("in_flight", subscription_id=201, synced_at=NOW - 5 * DAY),
            "unsearched_none": _track("unsearched_none", subscription_id=202, synced_at=NOW - 5 * DAY),
            "unsearched_empty": _track("unsearched_empty", subscription_id=203, synced_at=NOW - 5 * DAY),
            "cached": _track("cached", subscription_id=204, synced_at=NOW - 5 * DAY, cache_pending=True),
            "missing_sub": _track("missing_sub", subscription_id=205, synced_at=NOW - 5 * DAY),
        }
    }
    subs = {
        201: SimpleNamespace(id=201, last_search="2026-12-01 12:00:00"),
        202: SimpleNamespace(id=202, last_search=None),
        203: {"id": 203, "last_search": ""},
        204: SimpleNamespace(id=204, last_search="2026-12-01 12:00:00"),
    }
    deleted_ids = []

    res = retirement.retire_unfound_subscriptions(
        state,
        now=NOW,
        give_up_days=3,
        get_subscription=lambda sid: subs.get(sid),
        delete_subscription=lambda sid: deleted_ids.append(sid),
        has_active_download=lambda mid, item, sub: mid == "in_flight",
        in_library=lambda song: None,
        save=lambda _: None,
    )

    assert res == {"retired": 0, "completed": 0, "active": 5}
    assert deleted_ids == []
    for item in state["tracks"].values():
        assert item["status"] == "subscribed"


def test_retire_marks_completed_when_in_library_instead_of_retiring():
    retirement = load_retirement()
    state = {
        "tracks": {
            "mid1": _track("mid1", subscription_id=301, synced_at=NOW - 5 * DAY),
            "mid2": _track("mid2", subscription_id=302, synced_at=NOW - 5 * DAY),
        }
    }
    deleted_ids = []
    saves = []

    res = retirement.retire_unfound_subscriptions(
        state,
        now=NOW,
        give_up_days=3,
        get_subscription=lambda sid: SimpleNamespace(id=sid, last_search="2026-12-01 12:00:00"),
        delete_subscription=lambda sid: deleted_ids.append(sid),
        has_active_download=lambda mid, item, sub: False,
        in_library=lambda song: "/music/mid1.flac" if song["mid"] == "mid1" else None,
        save=lambda _: saves.append(True),
    )

    assert res == {"retired": 1, "completed": 1, "active": 0}
    assert deleted_ids == [302]
    assert len(saves) == 2
    assert state["tracks"]["mid1"]["status"] == "library"
    assert state["tracks"]["mid1"]["library_path"] == "/music/mid1.flac"
    assert state["tracks"]["mid1"]["search_pending"] is False
    assert state["tracks"]["mid2"]["status"] == "not_found"


def test_retire_disabled_when_give_up_days_non_positive():
    retirement = load_retirement()
    state = {
        "tracks": {
            "mid1": _track("mid1", subscription_id=401, synced_at=NOW - 30 * DAY),
            "mid2": _track("mid2", subscription_id=402, synced_at=NOW - 30 * DAY),
            "mid3": _track("mid3", status="pending", subscription_id=None),
        }
    }
    deleted_ids = []

    res = retirement.retire_unfound_subscriptions(
        state,
        now=NOW,
        give_up_days=0,
        get_subscription=lambda sid: SimpleNamespace(id=sid, last_search="2026-12-01 12:00:00"),
        delete_subscription=lambda sid: deleted_ids.append(sid),
        has_active_download=lambda mid, item, sub: False,
        in_library=lambda song: "/music/mid1.flac" if song["mid"] == "mid1" else None,
        save=lambda _: None,
    )

    assert res == {"retired": 0, "completed": 1, "active": 1}
    assert deleted_ids == []
    assert state["tracks"]["mid1"]["status"] == "library"
    assert state["tracks"]["mid2"]["status"] == "subscribed"


def test_process_pending_skips_not_found_and_reopen_requires_force_when_cooldown_zero():
    retirement = load_retirement()
    state = {
        "tracks": {
            "mid1": _track("mid1", status="not_found", subscription_id=None, attempts=3, not_found_at=NOW),
        }
    }
    subscribe_calls = []
    in_library_calls = []

    created = core.process_pending(
        state,
        now=NOW + DAY,
        limit=10,
        existing={"mid1": 999},
        in_library=lambda song: in_library_calls.append(song["mid"]),
        subscribe=lambda song: subscribe_calls.append(song["mid"]) or (1, ""),
        save=lambda _: None,
    )
    assert created == 0
    assert subscribe_calls == []
    assert in_library_calls == []
    assert state["tracks"]["mid1"]["status"] == "not_found"

    assert retirement.reopen_not_found(state, now=NOW + 100 * DAY, cooldown_days=0, force=False) == 0
    assert state["tracks"]["mid1"]["status"] == "not_found"

    assert retirement.reopen_not_found(state, now=NOW, cooldown_days=0, force=True) == 1
    assert state["tracks"]["mid1"]["status"] == "pending"
    assert state["tracks"]["mid1"]["attempts"] == 0


def test_reopen_not_found_respects_cooldown_days():
    retirement = load_retirement()
    state = {
        "tracks": {
            "recent": _track("recent", status="not_found", subscription_id=None, attempts=2, not_found_at=NOW - 5 * DAY),
            "expired": _track("expired", status="not_found", subscription_id=None, attempts=4, not_found_at=NOW - 10 * DAY),
            "vanished": _track("vanished", status="not_found", subscription_id=None, attempts=2, not_found_at=NOW - 10 * DAY, present=False),
        }
    }

    assert retirement.reopen_not_found(state, now=NOW, cooldown_days=7, force=False) == 1
    assert state["tracks"]["recent"]["status"] == "not_found"
    assert state["tracks"]["expired"]["status"] == "pending"
    assert state["tracks"]["expired"]["attempts"] == 0
    assert state["tracks"]["vanished"]["status"] == "not_found"


def test_lifecycle_represents_not_found_cleanly():
    state = {
        "tracks": {
            "mid1": {
                "present": True,
                "status": "not_found",
                "song": {"title": "Cold Track", "artists": ["Singer"]},
            }
        }
    }
    registry = {
        "hash1": {
            "files": ["01.Cold.flac"],
            "fullpaths": ["/download/album/01.Cold.flac"],
            "source_root": "/download/album",
            "matches": {"mid1": "01.Cold.flac"},
        }
    }

    result = lifecycle.song_lifecycle(state, {}, {}, [], file_exists=lambda *_: False)
    assert result["states"]["mid1"]["status"] == "not_found"
    assert result["states"]["mid1"]["status_label"] == "未搜到已跳过"
    assert result["counts"] == {"not_found": 1}

    # Ensure rank includes not_found when registry references a retired track
    with_registry = lifecycle.song_lifecycle(state, registry, {}, [], file_exists=lambda *_: False)
    assert with_registry["states"]["mid1"]["status"] in ("not_found", "unknown")


def test_retire_verifies_subscription_ownership_before_deleting():
    retirement = load_retirement()
    state = {
        "identity_aliases": {"netease:99": "aliased_mid"},
        "tracks": {
            "album_sub": _track("album_sub", subscription_id=501, synced_at=NOW - 5 * DAY),
            "wash_sub": _track("wash_sub", subscription_id=502, synced_at=NOW - 5 * DAY),
            "other_sub": _track("other_sub", subscription_id=503, synced_at=NOW - 5 * DAY),
            "owned_qq": _track("owned_qq", subscription_id=504, synced_at=NOW - 5 * DAY),
            "aliased_mid": _track("aliased_mid", subscription_id=505, synced_at=NOW - 5 * DAY),
        },
    }
    state["tracks"]["owned_qq"]["song"].update(source="qqmusic", source_id="owned_qq")
    state["tracks"]["aliased_mid"]["song"].update(source="qqmusic", source_id="aliased_mid")

    subs = {
        501: SimpleNamespace(id=501, music_type="album", best_version=0, media_source="qqmusic", media_id="album_sub", last_search="2026-12-01"),
        502: SimpleNamespace(id=502, music_type="recording", best_version=1, media_source="qqmusic", media_id="wash_sub", last_search="2026-12-01"),
        503: {"id": 503, "music_type": "recording", "best_version": 0, "media_source": "netease", "media_id": "different", "last_search": "2026-12-01"},
        504: SimpleNamespace(id=504, music_type="recording", best_version=0, media_source="qqmusic", media_id="owned_qq", last_search="2026-12-01"),
        505: {"id": 505, "music_type": "recording", "best_version": 0, "media_source": "netease", "media_id": "99", "last_search": "2026-12-01"},
    }
    deleted_ids = []

    res = retirement.retire_unfound_subscriptions(
        state,
        now=NOW,
        give_up_days=3,
        get_subscription=lambda sid: subs.get(sid),
        delete_subscription=lambda sid: deleted_ids.append(sid),
        has_active_download=lambda *_a: False,
        in_library=lambda *_a: None,
        save=lambda *_a: None,
    )

    assert res == {"retired": 2, "completed": 0, "active": 3}
    assert deleted_ids == [504, 505]
    assert state["tracks"]["album_sub"]["status"] == "subscribed"
    assert state["tracks"]["wash_sub"]["status"] == "subscribed"
    assert state["tracks"]["other_sub"]["status"] == "subscribed"
    assert state["tracks"]["owned_qq"]["status"] == "not_found"
    assert state["tracks"]["aliased_mid"]["status"] == "not_found"


def test_retire_isolates_per_subscription_deletion_errors():
    retirement = load_retirement()
    state = {
        "tracks": {
            "mid_err": _track("mid_err", subscription_id=601, synced_at=NOW - 5 * DAY),
            "mid_ok": _track("mid_ok", subscription_id=602, synced_at=NOW - 5 * DAY),
        }
    }
    subs = {
        601: SimpleNamespace(id=601, music_type="recording", best_version=0, media_source="qqmusic", media_id="mid_err", last_search="2026-12-01"),
        602: SimpleNamespace(id=602, music_type="recording", best_version=0, media_source="qqmusic", media_id="mid_ok", last_search="2026-12-01"),
    }
    deleted_ids = []
    errors = []

    def delete_sub(sid):
        if sid == 601:
            raise RuntimeError("db delete failed")
        deleted_ids.append(sid)

    res = retirement.retire_unfound_subscriptions(
        state,
        now=NOW,
        give_up_days=3,
        get_subscription=lambda sid: subs.get(sid),
        delete_subscription=delete_sub,
        has_active_download=lambda *_a: False,
        in_library=lambda *_a: None,
        save=lambda *_a: None,
        on_delete_error=lambda mid, sid, exc: errors.append((mid, sid, str(exc))),
    )

    assert res == {"retired": 1, "completed": 0, "active": 1}
    assert deleted_ids == [602]
    assert errors == [("mid_err", 601, "db delete failed")]
    assert state["tracks"]["mid_err"]["status"] == "subscribed"
    assert state["tracks"]["mid_err"]["subscription_id"] == 601
    assert state["tracks"]["mid_ok"]["status"] == "not_found"


def test_process_pending_reconcile_sets_synced_at_and_avoids_premature_retirement():
    retirement = load_retirement()
    state = {
        "tracks": {
            "reconciled": _track("reconciled", status="pending", subscription_id=None, first_seen=NOW - 10 * DAY, attempts=0),
        }
    }
    created = core.process_pending(
        state,
        now=NOW,
        limit=10,
        existing={"reconciled": 701},
        in_library=lambda _song: None,
        subscribe=lambda _song: (999, ""),
        save=lambda _s: None,
    )
    assert created == 0
    assert state["tracks"]["reconciled"]["status"] == "subscribed"
    assert state["tracks"]["reconciled"]["synced_at"] == NOW

    res = retirement.retire_unfound_subscriptions(
        state,
        now=NOW + DAY,
        give_up_days=3,
        get_subscription=lambda sid: SimpleNamespace(id=sid, last_search="2026-12-01"),
        delete_subscription=lambda sid: (_ for _ in ()).throw(AssertionError(f"Should not retire {sid}")),
        has_active_download=lambda *_a: False,
        in_library=lambda *_a: None,
        save=lambda *_a: None,
    )
    assert res == {"retired": 0, "completed": 0, "active": 1}
    assert state["tracks"]["reconciled"]["status"] == "subscribed"


def test_lifecycle_not_found_precedes_stale_download_errors():
    state = {
        "tracks": {
            "mid1": {
                "present": True,
                "status": "not_found",
                "song": {"title": "Retired Track", "artists": ["Singer"]},
            }
        }
    }
    stale_errors = {"mid1": {"at": NOW, "reason": "下载提交失败"}}
    result = lifecycle.song_lifecycle(state, {}, {}, [], file_exists=lambda *_: False, download_errors=stale_errors)
    assert result["states"]["mid1"]["status"] == "not_found"
    assert result["states"]["mid1"]["status_label"] == "未搜到已跳过"
    assert result["counts"] == {"not_found": 1}
