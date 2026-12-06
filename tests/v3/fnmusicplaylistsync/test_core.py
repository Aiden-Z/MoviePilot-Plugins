import importlib.util
import json
import sys
from pathlib import Path

import pytest

path = Path(__file__).parents[3] / "plugins.v3/fnmusicplaylistsync/core.py"
spec = importlib.util.spec_from_file_location("app.plugins.fnmusicplaylistsync.core", path)
core = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = core
spec.loader.exec_module(core)


def raw_song(number, *, artist="歌手", album="专辑", album_mid="album001"):
    return {
        "mid": f"song{number:05}",
        "name": f"歌曲 {number}",
        "singer": [{"name": artist}],
        "album": {"name": album, "mid": album_mid},
        "interval": 180,
    }


def envelope(songs, total, more):
    return {
        "code": 0,
        "req_0": {
            "code": 0,
            "data": {
                "songlist": songs,
                "total_song_num": total,
                "hasmore": int(more),
                "dirinfo": {"title": "我的歌单"},
            },
        },
    }


def snapshot(numbers, *, album_per_song=False):
    songs = [
        core.normalize_song(
            raw_song(n, album=f"专辑 {n}" if album_per_song else "专辑", album_mid=f"alb{n:03}" if album_per_song else "album001")
        )
        for n in numbers
    ]
    return {"id": "9060297214", "title": "我的歌单", "total": len(songs), "songs": songs}


def test_fetches_all_291_tracks_in_three_pages():
    offsets = []

    def request(pid, offset, count):
        offsets.append(offset)
        end = min(291, offset + count)
        return envelope([raw_song(n) for n in range(offset, end)], 291, end < 291)

    result = core.fetch_playlist(request, "9060297214", page_size=100)
    assert offsets == [0, 100, 200]
    assert len(result["songs"]) == result["total"] == 291


def test_does_not_accept_truncated_public_web_preview():
    with pytest.raises(core.PlaylistError, match="分页不完整"):
        core.fetch_playlist(lambda *_: envelope([raw_song(1)], 291, False), "1")


def test_repeated_page_is_not_treated_as_new_songs():
    with pytest.raises(core.PlaylistError, match="重复返回同一页"):
        core.fetch_playlist(lambda *_: envelope([raw_song(1)], 291, True), "1")


def test_changed_total_during_pagination_retries_whole_snapshot():
    def request(pid, offset, count):
        return envelope([raw_song(offset)], 2 if offset == 0 else 3, True)

    with pytest.raises(core.PlaylistError, match="歌单发生变化"):
        core.fetch_playlist(request, "1", page_size=1)


def test_invalid_and_private_playlist_response_does_not_become_empty_snapshot():
    with pytest.raises(core.PlaylistError):
        core.fetch_playlist(lambda *_: {"code": -1}, "1")


def test_filtered_qq_items_are_reported_and_not_silently_lost():
    data = envelope([raw_song(1)], 1, False)
    data["req_0"]["data"]["filtered_song"] = [{"songid": 325368696, "songtype": 13}]
    result = core.fetch_playlist(lambda *_: data, "1")
    state = core.merge_snapshot(None, result, 100)
    assert state["playlist"]["unavailable"] == [{"songid": 325368696, "songtype": 13}]
    assert core.summary(state)["tracked"] == 1


def test_special_qq_entry_is_completed_through_public_metadata_detail():
    data = envelope([raw_song(1)], 1, False)
    data["req_0"]["data"]["filtered_song"] = [{"songid": 325368696, "songtype": 13}]
    extra = raw_song(2)
    extra["id"] = 325368696
    result = core.fetch_playlist(lambda *_: data, "1", fetch_filtered=lambda _: [extra])
    assert result["total"] == 2
    assert len(result["songs"]) == 2
    assert result["unavailable"] == []


def test_unreadable_special_entry_does_not_block_readable_tracks():
    data = envelope([raw_song(1)], 1, False)
    data["req_0"]["data"]["filtered_song"] = [{"songid": 325368696, "songtype": 13}]
    result = core.fetch_playlist(lambda *_: data, "1", fetch_filtered=lambda _: [{"id": 325368696}])
    assert len(result["songs"]) == 1
    assert len(result["unavailable"]) == 1


@pytest.mark.parametrize("value", ["9060297214", "https://i2.y.qq.com/playlist?id=9060297214",
                                     "https://y.qq.com/n/ryqq_v2/playlist/9060297214"])
def test_parses_shared_urls_without_keeping_tracking_parameters(value):
    assert core.playlist_id(value) == "9060297214"


@pytest.mark.parametrize("value", ["https://qq.com.evil.test/?id=12", "file:///etc/passwd", "https://example.com/?id=12"])
def test_does_not_fetch_user_controlled_hosts(value):
    with pytest.raises(core.PlaylistError):
        core.playlist_id(value)


def test_simplified_normalization_and_bilingual_artist_keys():
    assert core.text_key("周杰倫") == core.text_key("周杰伦")
    assert core.text_key("11月的蕭邦") == core.text_key("11月的萧邦")
    assert "周杰伦" in core.artist_keys("周杰倫 (Jay Chou)")
    assert "jaychou" in core.artist_keys("周杰倫 (Jay Chou)")
    assert "伍佰" in core.artist_keys("伍佰 & China Blue")
    assert "邓紫棋" in core.artist_keys("G.E.M.邓紫棋")
    assert "acdc" in core.artist_keys("AC/DC")


def test_aggregate_albums_groups_tracks_and_prioritizes_multi_track_albums():
    s_single = core.normalize_song(raw_song(1, artist="梁博", album="给我一点温度", album_mid="alb_single"))
    s_multi1 = core.normalize_song(raw_song(2, artist="周杰伦", album="魔杰座", album_mid="alb_jay"))
    s_multi2 = core.normalize_song(raw_song(3, artist="周杰倫", album="魔杰座", album_mid="alb_jay"))
    s_multi3 = core.normalize_song(raw_song(4, artist="周杰伦", album="魔杰座", album_mid="alb_jay"))
    snap = {"id": "1", "title": "FN", "total": 4, "songs": [s_single, s_multi1, s_multi2, s_multi3]}
    state = core.merge_snapshot(None, snap, 100.0)
    albums = core.aggregate_albums(state, 100.0)
    assert len(albums) == 2

    created = []

    def sub_album(alb):
        created.append(alb["album"])
        return 500 + len(created), ""

    count = core.process_pending_albums(
        state, now=100.0, limit=1, existing_albums={}, subscribe_album=sub_album, save=lambda _: None, workers=1
    )
    assert count == 1
    # Multi-track album (3 songs) MUST be prioritized ahead of single-track album (1 song)!
    assert created == ["魔杰座"]
    jay_alb = albums[core.canonical_album_key(s_multi1)]
    assert jay_alb["status"] == "subscribed"
    assert jay_alb["subscription_id"] == 501
    for mid in ("song00002", "song00003", "song00004"):
        assert state["tracks"][mid]["status"] == "subscribed"
        assert state["tracks"][mid]["subscription_id"] == 501


def test_album_marks_library_only_when_all_present_tracks_are_library_and_reopens_on_new_track():
    s1 = core.normalize_song(raw_song(1, artist="周杰伦", album="范特西", album_mid="alb_f"))
    s2 = core.normalize_song(raw_song(2, artist="周杰伦", album="范特西", album_mid="alb_f"))
    state = core.merge_snapshot(None, {"id": "1", "title": "FN", "total": 1, "songs": [s1]}, 100.0)
    state["tracks"]["song00001"]["status"] = "library"
    albums = core.aggregate_albums(state, 100.0)
    gkey = core.canonical_album_key(s1)
    assert albums[gkey]["status"] == "library"

    # User adds a second song from the same album later that isn't in library yet
    state = core.merge_snapshot(state, {"id": "1", "title": "FN", "total": 2, "songs": [s1, s2]}, 200.0)
    albums = core.aggregate_albums(state, 200.0)
    assert albums[gkey]["status"] == "pending"


def test_multiple_playlist_inputs_and_errors():
    assert core.playlist_ids("9060297214\nhttps://y.qq.com/n/ryqq_v2/playlist/9450108630\n\n9060297214") == ["9060297214", "9450108630"]
    with pytest.raises(core.PlaylistError, match="第 2 行"):
        core.playlist_ids("12\nhttps://example.test/playlist?id=34")
    with pytest.raises(core.PlaylistError, match="至少"):
        core.playlist_ids("\n  \n")


def multi_snapshot(pid, numbers):
    result = snapshot(numbers, album_per_song=True)
    result.update(id=pid, title=f"歌单 {pid}")
    return result


def test_removal_from_one_playlist_does_not_remove_membership_in_another():
    state = core.merge_playlists(None, {"1": multi_snapshot("1", [1, 2]), "2": multi_snapshot("2", [2, 3])}, {}, ["1", "2"], 100)
    state = core.merge_playlists(state, {"1": multi_snapshot("1", [1]), "2": multi_snapshot("2", [2, 3])}, {}, ["1", "2"], 200)
    assert state["tracks"]["song00002"]["present"]
    assert state["tracks"]["song00002"]["playlist_ids"] == ["2"]
    assert core.summary(state)["tracked"] == 3


def test_failure_in_one_playlist_preserves_previous_snapshot():
    state = core.merge_playlists(None, {"1": multi_snapshot("1", [1, 2]), "2": multi_snapshot("2", [2, 3])}, {}, ["1", "2"], 100)
    state = core.merge_playlists(state, {"2": multi_snapshot("2", [3, 4])}, {"1": "temporary error"}, ["1", "2"], 200)
    assert state["tracks"]["song00001"]["present"]
    assert state["tracks"]["song00004"]["present"]
    assert state["playlists"]["1"]["last_error"] == "temporary error"
    assert core.summary(state)["tracked"] == 4


def test_restart_and_unchanged_multi_playlist_do_not_duplicate_album_subscriptions():
    inputs = {"1": multi_snapshot("1", [1, 2]), "2": multi_snapshot("2", [2, 3])}
    state = core.merge_playlists(None, inputs, {}, ["1", "2"], 100)
    core.aggregate_albums(state, 100)
    for alb in state["albums"].values():
        alb.update(status="subscribed", subscription_id=42, search_pending=False, search_requested_at=101)
    state = json.loads(json.dumps(state))
    state = core.merge_playlists(state, inputs, {}, ["1", "2"], 200)
    core.aggregate_albums(state, 200)
    assert core.process_pending_albums(
        state, now=200, limit=0, existing_albums={},
        subscribe_album=lambda _: pytest.fail("duplicate"), save=lambda _: None
    ) == 0


def test_clean_album_title_strips_packaging_suffixes_but_preserves_recording_versions():
    assert core.clean_album_title("÷ (Deluxe)") == "÷"
    assert core.clean_album_title("x (Deluxe Edition)") == "x"
    assert core.clean_album_title("Save Rock And Roll (Explicit)") == "Save Rock And Roll"
    assert core.clean_album_title("The Wall (2011 Remastered Version)") == "The Wall"
    assert core.clean_album_title("Random Access Memories (10th Anniversary Edition)") == "Random Access Memories"
    assert core.clean_album_title("魔杰座 (豪华版)") == "魔杰座"
    assert core.clean_album_title("迷藏（数字专辑）") == "迷藏"
    # Recording versions & non-packaging identifiers MUST be preserved
    assert core.clean_album_title("Plain Jane (Remix)") == "Plain Jane (Remix)"
    assert core.clean_album_title("Unplugged (Live)") == "Unplugged (Live)"
    assert core.clean_album_title("AVĪCI (01)") == "AVĪCI (01)"
    # Never strip into empty string
    assert core.clean_album_title("(Deluxe)") == "(Deluxe)"
