import pytest

from test_core import core, envelope, raw_song
from test_netease import raw as netease_raw


def test_normalize_netease_song_privilege_and_nocopyright():
    assert core.normalize_netease_song(netease_raw(1))["copyright_unavailable"] is False
    assert core.normalize_netease_song(netease_raw(2), privilege={"st": 0})["copyright_unavailable"] is False
    assert core.normalize_netease_song(netease_raw(3), privilege={"st": -200})["copyright_unavailable"] is True
    assert core.normalize_netease_song(netease_raw(4), privilege={"st": -1})["copyright_unavailable"] is True
    assert core.normalize_netease_song(netease_raw(5, noCopyrightRcmd={"type": 1}))["copyright_unavailable"] is True
    assert core.normalize_netease_song(netease_raw(6, noCopyrightRcmd=None), privilege={"st": "bad"})["copyright_unavailable"] is False


def test_netease_copyright_unavailable_song_stays_present():
    def request(route, query):
        if route == "/playlist/detail":
            return {
                "code": 200,
                "playlist": {
                    "name": "版权测试歌单",
                    "trackCount": 3,
                    "trackIds": [{"id": 100}, {"id": 101}, {"id": 102}],
                    "tracks": [netease_raw(100), netease_raw(101, noCopyrightRcmd={"type": 1, "typeDesc": "无版权"})],
                },
                "privileges": [
                    {"id": 100, "st": -200},
                    {"id": 101, "st": 0},
                ],
            }
        assert route == "/song/detail"
        assert query["ids"] == "102"
        return {
            "code": 200,
            "songs": [netease_raw(102)],
            "privileges": [{"id": 102, "st": -100}],
        }

    snapshot = core.fetch_netease_playlist(request, "1")
    assert snapshot["total"] == 3
    assert len(snapshot["songs"]) == 3
    merged = core.merge_playlists(None, {"netease:1": snapshot}, {}, ["netease:1"], now=1000.0)

    for sid in ("100", "101", "102"):
        item = merged["tracks"][f"netease:{sid}"]
        assert item["present"] is True
        assert item["song"]["copyright_unavailable"] is True
        assert item["ever_in_playlist"] is True


def test_silent_vanish_from_upstream_preserves_library_and_fnmusic_flags():
    previous = {
        "version": 2,
        "playlists": {
            "netease:1": {"id": "netease:1", "title": "歌单", "total": 1, "mids": ["netease:100"], "enabled": True}
        },
        "tracks": {
            "netease:100": {
                "status": "library",
                "library_path": "/music/Artist/Track.flac",
                "fnmusic_synced": True,
                "fnmusic_track_guid": "trk-1",
                "present": True,
                "playlist_ids": ["netease:1"],
                "attempts": 1,
                "first_seen": 1000.0,
                "last_seen": 1000.0,
                "song": core.normalize_netease_song(netease_raw(100)),
            }
        },
    }
    empty_snapshot = {
        "id": "netease:1",
        "title": "歌单",
        "total": 0,
        "songs": [],
        "unavailable": [],
        "member_ids": [],
    }

    merged = core.merge_playlists(previous, {"netease:1": empty_snapshot}, {}, ["netease:1"], now=2000.0)
    item = merged["tracks"]["netease:100"]
    assert item["present"] is False
    assert item["status"] == "library"
    assert item["library_path"] == "/music/Artist/Track.flac"
    assert item["fnmusic_synced"] is True
    assert item["fnmusic_track_guid"] == "trk-1"
    assert item["ever_in_playlist"] is True

    restored_snapshot = {
        "id": "netease:1",
        "title": "歌单",
        "total": 1,
        "songs": [core.normalize_netease_song(netease_raw(100), privilege={"st": -200})],
        "unavailable": [],
        "member_ids": ["netease:100"],
    }
    restored = core.merge_playlists(merged, {"netease:1": restored_snapshot}, {}, ["netease:1"], now=3000.0)
    restored_item = restored["tracks"]["netease:100"]
    assert restored_item["present"] is True
    assert restored_item["status"] == "library"
    assert restored_item["library_path"] == "/music/Artist/Track.flac"
    assert restored_item["fnmusic_synced"] is True
    assert restored_item["fnmusic_track_guid"] == "trk-1"
    assert restored_item["song"]["copyright_unavailable"] is True


def test_qq_filtered_song_with_recovered_metadata_stays_present():
    data = envelope([raw_song(1)], 1, False)
    data["req_0"]["data"]["filtered_song"] = [{"songid": 325368696, "songtype": 13}]
    extra = raw_song(2)
    extra["id"] = 325368696

    snapshot = core.fetch_playlist(lambda *_: data, "1", fetch_filtered=lambda _: [extra])
    assert snapshot["total"] == 2
    assert snapshot["unavailable"] == []
    by_mid = {song["mid"]: song for song in snapshot["songs"]}
    assert by_mid["song00001"]["copyright_unavailable"] is False
    assert by_mid["song00002"]["copyright_unavailable"] is True

    merged = core.merge_playlists(None, {"1": snapshot}, {}, ["1"], now=1000.0)
    recovered = merged["tracks"]["song00002"]
    assert recovered["present"] is True
    assert recovered["song"]["copyright_unavailable"] is True
    assert recovered["ever_in_playlist"] is True


def test_summary_includes_not_found_and_fnmusic_synced_counts():
    empty_summary = core.summary({"tracks": {}, "playlists": {}})
    assert empty_summary["not_found"] == 0
    assert empty_summary["fnmusic_synced"] == 0
    assert isinstance(empty_summary["not_found"], int)
    assert isinstance(empty_summary["fnmusic_synced"], int)

    state = {
        "playlists": {"1": {"id": "1", "enabled": True}},
        "tracks": {
            "t1": {"present": True, "status": "pending"},
            "t2": {"present": True, "status": "subscribed"},
            "t3": {"present": True, "status": "library", "fnmusic_synced": True},
            "t4": {"present": True, "status": "library", "fnmusic_synced": False},
            "t5": {"present": True, "status": "failed"},
            "t6": {"present": True, "status": "not_found"},
            "t7": {"present": True, "status": "not_found"},
            "t8": {"present": False, "status": "not_found", "fnmusic_synced": True},
        },
    }
    overview = core.summary(state)
    assert overview["tracked"] == 7
    assert overview["pending"] == 1
    assert overview["subscribed"] == 1
    assert overview["library"] == 2
    assert overview["failed"] == 1
    assert overview["not_found"] == 2
    assert overview["fnmusic_synced"] == 1
