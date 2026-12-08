import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from test_core import core  # noqa: F401 - registers app.plugins.fnmusicplaylistsync.core

ROOT = Path(__file__).parents[3] / "plugins.v3/fnmusicplaylistsync"


def load_fnmusic():
    spec = importlib.util.spec_from_file_location("app.plugins.fnmusicplaylistsync.fnmusic", ROOT / "fnmusic.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


EXPECTED_SALT = "NDzZTVxnRKP8Z0jXg1VAMonaG8akvh"
EXPECTED_API_KEY = "6D5602D4-A342-4799-A0F0-BB795E7167D0"


def _expected_sign(pathname: str, authx_header: str, data_str: str) -> str:
    parts = dict(item.split("=", 1) for item in authx_header.split("&"))
    data_md5 = hashlib.md5(data_str.encode("utf-8")).hexdigest()
    raw = "_".join([EXPECTED_SALT, pathname, parts["nonce"], parts["timestamp"], data_md5, EXPECTED_API_KEY])
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


@pytest.mark.parametrize(
    ("host", "expected_url"),
    [
        ("http://192.168.1.10:5666", "http://192.168.1.10:5666/music/api/v1/playlist/list"),
        ("https://fn.example.com", "https://fn.example.com/music/api/v1/playlist/list"),
        ("https://fn.example.com/music", "https://fn.example.com/music/api/v1/playlist/list"),
        ("https://fn.example.com/music/api/v1", "https://fn.example.com/music/api/v1/playlist/list"),
        ("https://fn.example.com/music/api/v1/", "https://fn.example.com/music/api/v1/playlist/list"),
    ],
)
def test_base_url_normalization(host, expected_url):
    fnmusic = load_fnmusic()
    seen_urls = []

    def transport(method, url, headers, body, timeout):
        seen_urls.append((method, url))
        if url.endswith("/user/password-login"):
            return 200, {}, json.dumps({"code": 0, "data": {"userToken": "tok-norm"}})
        return 200, {}, json.dumps({"code": 0, "data": []})

    client = fnmusic.FnMusicClient(host, "alice", "secret-pw", transport=transport)
    assert client.list_playlists() == []
    assert seen_urls[1] == ("GET", expected_url)


def test_authx_signature_format_and_401_relogin():
    fnmusic = load_fnmusic()
    requests = []
    login_count = 0
    playlist_calls = 0

    def transport(method, url, headers, body, timeout):
        nonlocal login_count, playlist_calls
        parsed = urlsplit(url)
        body_text = body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else (body or "")
        requests.append({"method": method, "url": url, "path": parsed.path, "query": parsed.query,
                         "headers": dict(headers), "body": body_text})

        authx = headers.get("authx", "")
        assert re.fullmatch(r"nonce=\d{6}&timestamp=\d+&sign=[0-9a-f]{32}", authx)

        if parsed.path == "/music/api/v1/user/password-login":
            login_count += 1
            payload = json.loads(body_text)
            assert payload["username"] == "alice"
            assert payload["password"] == hashlib.sha256(b"super-secret-pass").hexdigest()
            assert payload["deviceId"]
            expected = _expected_sign(parsed.path, authx, body_text)
            assert authx.endswith(f"sign={expected}")
            token = f"tok-{login_count}"
            return 200, {}, json.dumps({"code": 0, "data": {"userToken": token, "user": {"username": "alice"}}})

        if parsed.path == "/music/api/v1/playlist/list":
            playlist_calls += 1
            expected = _expected_sign(parsed.path, authx, "")
            assert authx.endswith(f"sign={expected}")
            if playlist_calls == 1:
                assert headers.get("Cookie") == "music-token=tok-1"
                return 401, {}, json.dumps({"code": 401, "msg": "token expired"})
            assert headers.get("Cookie") == "music-token=tok-2"
            return 200, {}, json.dumps({"code": 0, "data": [{"guid": "pl-1", "name": "FN", "trackCount": 0}]})

        if parsed.path == "/music/api/v1/search/track":
            unquoted_sorted = "&".join(
                f"{k}={v}" for k, v in sorted((k, unquote(v)) for k, v in (p.split("=", 1) for p in parsed.query.split("&")))
            )
            expected = _expected_sign(parsed.path, authx, unquoted_sorted)
            assert authx.endswith(f"sign={expected}")
            return 200, {}, json.dumps({"code": 0, "data": {"list": [{"guid": "t-1", "title": "周杰伦"}], "total": 1}})

        raise AssertionError(f"Unexpected path: {parsed.path}")

    client = fnmusic.FnMusicClient("http://127.0.0.1:5666", "alice", "super-secret-pass", transport=transport)
    playlists = client.list_playlists()
    assert playlists == [{"guid": "pl-1", "name": "FN", "trackCount": 0}]
    assert login_count == 2
    assert playlist_calls == 2

    found = client.search_tracks("周杰伦")
    assert found == [{"guid": "t-1", "title": "周杰伦"}]


def test_double_401_stops_after_single_relogin_and_redacts_secrets():
    fnmusic = load_fnmusic()
    login_attempts = 0
    secret_pw = "Pw!401Double"
    secret_tok = "tok-401-secret"

    def transport(method, url, headers, body, timeout):
        nonlocal login_attempts
        if url.endswith("/user/password-login"):
            login_attempts += 1
            return 200, {}, json.dumps({"code": 0, "data": {"userToken": f"{secret_tok}-{login_attempts}"}})
        return 401, {}, json.dumps({"code": 401, "msg": f"expired for {secret_tok}-1 and {secret_pw}"})

    client = fnmusic.FnMusicClient("http://127.0.0.1:5666", "alice", secret_pw, transport=transport)
    with pytest.raises(fnmusic.FnMusicError) as exc_info:
        client.list_playlists()
    assert login_attempts == 2
    assert client._token is None
    err = str(exc_info.value)
    assert secret_pw not in err
    assert secret_tok not in err


def test_non_json_401_auto_relogins_and_double_401_clears_cached_token():
    fnmusic = load_fnmusic()
    login_count = 0
    calls = 0

    def relogin_transport(method, url, headers, body, timeout):
        nonlocal login_count, calls
        if url.endswith("/user/password-login"):
            login_count += 1
            return 200, {}, json.dumps({"code": 0, "data": {"userToken": f"tok-html-{login_count}"}})
        calls += 1
        if calls == 1:
            assert headers.get("Cookie") == "music-token=tok-html-1"
            return 401, {}, b"<html><body>401 Unauthorized</body></html>"
        assert headers.get("Cookie") == "music-token=tok-html-2"
        return 200, {}, json.dumps({"code": 0, "data": [{"guid": "pl-ok", "name": "FN"}]})

    client = fnmusic.FnMusicClient("http://127.0.0.1:5666", "alice", "pw", transport=relogin_transport)
    assert client.list_playlists() == [{"guid": "pl-ok", "name": "FN"}]
    assert login_count == 2
    assert calls == 2
    assert client._token == "tok-html-2"

    # Double non-JSON 401 and double JSON code=40100 must both clear client._token on failure
    for mode in ("non_json", "api_code"):
        attempts = 0
        secret_tok = "tok-stale-double"

        def fail_twice_transport(method, url, headers, body, timeout, *, _mode=mode):
            nonlocal attempts
            if url.endswith("/user/password-login"):
                attempts += 1
                return 200, {}, json.dumps({"code": 0, "data": {"userToken": f"{secret_tok}-{attempts}"}})
            if _mode == "non_json":
                return 401, {}, b"Unauthorized plain text"
            return 200, {}, json.dumps({"code": 40100, "msg": "token expired"})

        failing_client = fnmusic.FnMusicClient("http://127.0.0.1:5666", "alice", "pw", transport=fail_twice_transport)
        with pytest.raises(fnmusic.FnMusicError):
            failing_client.list_playlists()
        assert attempts == 2
        assert failing_client._token is None


def test_client_endpoints_pagination_chunking_and_create_payload():
    fnmusic = load_fnmusic()
    calls = []

    def transport(method, url, headers, body, timeout):
        parsed = urlsplit(url)
        body_text = body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else (body or "")
        calls.append((method, parsed.path, parsed.query, body_text))

        if parsed.path == "/music/api/v1/user/password-login":
            return 200, {}, json.dumps({"userToken": "tok-unwrapped"})

        if parsed.path == "/music/api/v1/shared-library/scan-all":
            assert body_text == "{}"
            return 200, {}, json.dumps({"code": 0, "data": {}})

        if parsed.path == "/music/api/v1/playlist/create":
            payload = json.loads(body_text)
            assert payload == {"name": "FN"}
            return 200, {}, json.dumps({"code": 0, "data": {"guid": "pl-fn", "name": "FN"}})

        if parsed.path == "/music/api/v1/track/list":
            qs = parse_qs(parsed.query)
            page = int(qs["page"][0])
            size = int(qs["size"][0])
            assert size == 200
            if page == 1:
                items = [{"guid": f"g-{i}", "title": f"Song {i}"} for i in range(200)]
            else:
                items = [{"guid": f"g-{i}", "title": f"Song {i}"} for i in range(200, 250)]
            return 200, {}, json.dumps({"code": 0, "data": {"list": items, "total": 250}})

        if parsed.path == "/music/api/v1/playlist/add-track":
            payload = json.loads(body_text)
            assert payload["guid"] == "pl-fn"
            assert 1 <= len(payload["trackGUIDs"]) <= 50
            return 200, {}, json.dumps({"code": 0, "data": True})

        raise AssertionError(f"Unexpected path: {parsed.path}")

    now_box = [100.0]
    client = fnmusic.FnMusicClient(
        "https://fn.example.com/music",
        "alice",
        "pw",
        transport=transport,
        clock=lambda: now_box[0],
    )
    assert client.scan_all() is True
    assert client.scan_all() is False  # debounced within 60s
    now_box[0] = 165.0
    assert client.scan_all() is True

    created = client.create_playlist("FN")
    assert created["guid"] == "pl-fn"

    all_tracks = client.list_all_tracks()
    assert len(all_tracks) == 250

    guids = [f"g-{i}" for i in range(120)]
    assert client.add_tracks_to_playlist("pl-fn", guids) is True
    add_batches = [json.loads(b)["trackGUIDs"] for m, p, _, b in calls if p == "/music/api/v1/playlist/add-track"]
    assert [len(batch) for batch in add_batches] == [50, 50, 20]


def test_pagination_continues_when_server_caps_page_size_below_requested():
    fnmusic = load_fnmusic()
    dataset = [{"guid": f"cap-{i}", "title": f"Track {i}"} for i in range(5)]
    pages_requested = []

    def transport(method, url, headers, body, timeout):
        parsed = urlsplit(url)
        if parsed.path == "/music/api/v1/user/password-login":
            return 200, {}, json.dumps({"code": 0, "data": {"userToken": "tok-cap"}})
        qs = parse_qs(parsed.query)
        page = int(qs["page"][0])
        assert int(qs["size"][0]) == 200
        pages_requested.append((parsed.path, page))
        start = (page - 1) * 2
        chunk = dataset[start : start + 2]
        return 200, {}, json.dumps({"code": 0, "data": {"list": chunk, "total": len(dataset)}})

    client = fnmusic.FnMusicClient("http://127.0.0.1:5666", "alice", "pw", transport=transport)
    all_tracks = client.list_all_tracks()
    playlist_tracks = client.list_playlist_tracks("pl-1")

    assert [t["guid"] for t in all_tracks] == [f"cap-{i}" for i in range(5)]
    assert [t["guid"] for t in playlist_tracks] == [f"cap-{i}" for i in range(5)]
    assert pages_requested == [
        ("/music/api/v1/track/list", 1),
        ("/music/api/v1/track/list", 2),
        ("/music/api/v1/track/list", 3),
        ("/music/api/v1/track/playlist-detail/list", 1),
        ("/music/api/v1/track/playlist-detail/list", 2),
        ("/music/api/v1/track/playlist-detail/list", 3),
    ]


def test_match_fnmusic_track_prefers_path_suffix_then_title_artist_fallback():
    fnmusic = load_fnmusic()
    tracks = [
        {
            "guid": "fn-path-match",
            "title": "Totally Different Tag Title",
            "artists": [{"name": "Other Artist"}],
            "album": {"name": "叶惠美"},
            "audioSpec": {"path": "/vol2/EmbyStorage/音乐/周杰伦/叶惠美 (2003)/01 - 以父之名.m4a"},
        },
        {
            "guid": "fn-meta-match",
            "title": "七里香（Live 版）",
            "artists": [{"name": "周杰伦"}, {"name": "嘉宾"}],
            "album": {"name": "七里香"},
            "audioSpec": {"path": "/vol2/EmbyStorage/other/track2.flac"},
        },
        {
            "guid": "fn-plain-match",
            "title": "Hello, World!",
            "artists": ["Adele"],
            "album": "25",
            "audioSpec": {"path": "/vol2/EmbyStorage/adele/hello.flac"},
        },
    ]

    # 1) Cross-mount path suffix match wins over title/artist mismatch
    song1 = {"title": "以父之名", "artists": ["周杰伦"], "album": "叶惠美"}
    lib_path1 = "/Volumes/Media_5_32/EmbyStorage/音乐/周杰伦/叶惠美 (2003)/01 - 以父之名.m4a"
    assert fnmusic.match_fnmusic_track(song1, lib_path1, tracks) == "fn-path-match"

    # 2) Fallback normalized (title, artist) with punctuation/bracket/multi-artist differences
    song2 = {"title": "七里香 (Live 版)", "artists": ["周杰伦"]}
    assert fnmusic.match_fnmusic_track(song2, "/missing/nonexistent/nope.mp3", tracks) == "fn-meta-match"

    # 3) Case/punctuation normalization
    song3 = {"title": "hello world", "artists": ["adele"]}
    assert fnmusic.match_fnmusic_track(song3, "", tracks) == "fn-plain-match"

    # 4) Bracket alias + multi-artist slash string
    tracks.append(
        {
            "guid": "fn-bracket-multi",
            "title": "珊瑚海 (《电影》插曲)",
            "artists": "周杰伦 / 梁心颐",
            "audioSpec": {"path": "/vol2/other/track4.flac"},
        }
    )
    assert fnmusic.match_fnmusic_track({"title": "珊瑚海", "artists": ["梁心颐", "周杰伦"]}, "", tracks) == "fn-bracket-multi"

    # 5) 2-segment suffix and artist-verified stem-only fallback
    tracks.append(
        {
            "guid": "fn-2seg",
            "title": "Unrelated",
            "artists": ["Unknown"],
            "audioSpec": {"path": "/mnt/music/AlbumX/02 - TrackTwo.flac"},
        }
    )
    assert fnmusic.match_fnmusic_track({"title": "X", "artists": ["Y"]}, "/other/AlbumX/02 - TrackTwo.flac", tracks) == "fn-2seg"
    assert fnmusic.match_fnmusic_track({"title": "X", "artists": ["Y"]}, "/elsewhere/02 - TrackTwo.m4a", tracks) is None
    assert fnmusic.match_fnmusic_track({"title": "X", "artists": ["Unknown"]}, "/elsewhere/02 - TrackTwo.m4a", tracks) == "fn-2seg"

    # 6) Unmatched song returns None
    assert fnmusic.match_fnmusic_track({"title": "不存在的歌", "artists": ["无人"]}, "", tracks) is None


def test_match_fnmusic_track_rejects_common_stem_across_artists_and_falls_back_to_singular_artist():
    fnmusic = load_fnmusic()
    tracks = [
        {
            "guid": "fn-intro-a",
            "title": "Intro A",
            "artists": [{"name": "Artist A"}],
            "audioSpec": {"path": "/vol2/Artist A/Album A/01 - Intro.flac"},
        },
        {
            "guid": "fn-intro-b",
            "title": "Intro B",
            "artists": [],
            "artist": "Artist B",
            "audioSpec": {"path": "/vol2/Artist B/Album B/01 - Intro.flac"},
        },
        {
            "guid": "fn-meta-winner",
            "title": "真正歌名",
            "artists": [{"name": "周杰伦"}],
            "audioSpec": {"path": "/vol2/周杰伦/某专辑/track_99.flac"},
        },
    ]

    # Common stem from a different artist must NOT match (even with multiple or single stem hits)
    assert fnmusic.match_fnmusic_track(
        {"title": "Intro C", "artists": ["Artist C"]},
        "/lib/Artist C/Album C/01 - Intro.flac",
        tracks,
    ) is None
    assert fnmusic.match_fnmusic_track(
        {"title": "Intro C", "artists": ["Artist C"]},
        "/lib/Artist C/Album C/01 - Intro.flac",
        [tracks[0]],
    ) is None

    # Metadata (title, artist) match must run before weak stem-only fallback
    assert fnmusic.match_fnmusic_track(
        {"title": "真正歌名", "artists": [], "artist": "周杰伦"},
        "/lib/周杰伦/合集/01 - Intro.flac",
        tracks,
    ) == "fn-meta-winner"

    # Empty artists=[] must not shadow singular artist on stem-only match either
    assert fnmusic.match_fnmusic_track(
        {"title": "Different Tag", "artists": [], "artist": "Artist B"},
        "/lib/Artist B/Another Album/01 - Intro.flac",
        tracks,
    ) == "fn-intro-b"


class FakeFnClient:
    def __init__(self, *, playlists=None, playlist_tracks=None, all_tracks=None, fail_error=None):
        self.playlists = list(playlists or [])
        self.playlist_tracks = dict(playlist_tracks or {})
        self.all_tracks = list(all_tracks or [])
        self.fail_error = fail_error
        self.scan_calls = 0
        self.created_calls = []
        self.added_calls = []
        self.removed_calls = []
        self.password = "TopSecretPass123!"
        self._token = "tok-secret-999"

    def scan_all(self):
        if self.fail_error:
            raise self.fail_error
        self.scan_calls += 1
        return True

    def list_playlists(self):
        if self.fail_error:
            raise self.fail_error
        return list(self.playlists)

    def create_playlist(self, title: str):
        self.created_calls.append(title)
        pl = {"guid": f"pl-{len(self.playlists) + 1}", "name": title, "trackCount": 0}
        self.playlists.append(pl)
        self.playlist_tracks[pl["guid"]] = []
        return pl

    def list_playlist_tracks(self, playlist_guid: str):
        return list(self.playlist_tracks.get(playlist_guid, []))

    def list_all_tracks(self):
        return list(self.all_tracks)

    def add_tracks_to_playlist(self, playlist_guid: str, track_guids: list[str]):
        self.added_calls.append((playlist_guid, list(track_guids)))
        existing = self.playlist_tracks.setdefault(playlist_guid, [])
        existing_guids = {t["guid"] for t in existing}
        for guid in track_guids:
            if guid not in existing_guids:
                existing.append({"guid": guid})
                existing_guids.add(guid)
        return True


def test_sync_fnmusic_creates_merged_fn_playlist_and_adds_library_tracks_once():
    fnmusic = load_fnmusic()
    state = {
        "version": 2,
        "tracks": {
            "mid_qq": {
                "status": "library",
                "present": True,
                "library_path": "/Volumes/Media/音乐/周杰伦/叶惠美/01 - 以父之名.m4a",
                "song": {"mid": "mid_qq", "source": "qqmusic", "title": "以父之名", "artists": ["周杰伦"]},
            },
            "mid_ne": {
                "status": "library",
                "present": True,
                "library_path": "/Volumes/Media/音乐/陈奕迅/U87/浮夸.flac",
                "song": {"mid": "mid_ne", "source": "netease", "title": "浮夸", "artists": ["陈奕迅"]},
            },
            "mid_sub": {
                "status": "subscribed",
                "present": True,
                "song": {"mid": "mid_sub", "source": "qqmusic", "title": "晴天", "artists": ["周杰伦"]},
            },
        },
    }
    client = FakeFnClient(
        playlists=[],
        all_tracks=[
            {
                "guid": "fn-qq-1",
                "title": "以父之名",
                "artists": [{"name": "周杰伦"}],
                "audioSpec": {"path": "/vol2/音乐/周杰伦/叶惠美/01 - 以父之名.m4a"},
            },
            {
                "guid": "fn-ne-1",
                "title": "浮夸",
                "artists": [{"name": "陈奕迅"}],
                "audioSpec": {"path": "/vol2/音乐/陈奕迅/U87/浮夸.flac"},
            },
            {
                "guid": "fn-other",
                "title": "晴天",
                "artists": [{"name": "周杰伦"}],
                "audioSpec": {"path": "/vol2/音乐/周杰伦/叶惠美/晴天.flac"},
            },
        ],
    )

    res = fnmusic.sync_fnmusic_playlist(state, client, playlist_name="FN", remove_missing=False, now=1000.0)
    assert res["success"] is True
    assert res["added"] == 3
    assert res["discovered"] == 1
    assert res["removed"] == 0
    assert res["matched"] == 3
    assert res["unmatched"] == 0
    assert client.created_calls == ["FN"]
    assert client.scan_calls == 1
    assert state["tracks"]["mid_qq"]["fnmusic_synced"] is True
    assert state["tracks"]["mid_qq"]["fnmusic_track_guid"] == "fn-qq-1"
    assert state["tracks"]["mid_qq"]["fnmusic_synced_at"] == 1000.0
    assert state["tracks"]["mid_ne"]["fnmusic_synced"] is True
    assert state["tracks"]["mid_ne"]["fnmusic_track_guid"] == "fn-ne-1"
    # Direct Feiniu reconciliation discovers mid_sub directly from Feiniu library!
    assert state["tracks"]["mid_sub"]["status"] == "library"
    assert state["tracks"]["mid_sub"]["fnmusic_synced"] is True
    assert state["tracks"]["mid_sub"]["fnmusic_track_guid"] == "fn-other"

    # Second run within cooldown: no scan, no duplicate add
    res2 = fnmusic.sync_fnmusic_playlist(state, client, playlist_name="FN", remove_missing=False, now=1020.0)
    assert res2["success"] is True
    assert res2["added"] == 0
    assert client.scan_calls == 1
    assert len(client.added_calls) == 1


def test_sync_fnmusic_never_removes_on_copyright_vanish_and_respects_manual_removal():
    fnmusic = load_fnmusic()
    state = {
        "version": 2,
        "tracks": {
            "mid_vanished": {
                "status": "library",
                "present": False,  # vanished upstream due to copyright takedown
                "library_path": "/vol2/音乐/A/T1.flac",
                "fnmusic_synced": True,
                "fnmusic_track_guid": "fn-t1",
                "song": {"mid": "mid_vanished", "title": "T1", "artists": ["A"]},
            },
            "mid_manual_removed": {
                "status": "library",
                "present": True,
                "library_path": "/vol2/音乐/B/T2.flac",
                "fnmusic_synced": True,
                "fnmusic_track_guid": "fn-t2",
                "song": {"mid": "mid_manual_removed", "title": "T2", "artists": ["B"]},
            },
        },
        "fnmusic": {
            "playlist_guid": "pl-fn",
            "pushed_guids": {"pl-fn": ["fn-t1", "fn-t2"]},
        },
    }
    client = FakeFnClient(
        playlists=[{"guid": "pl-fn", "name": "FN"}],
        # Track 2 was manually removed from FN in Feiniu App; Track 1 remains in FN
        playlist_tracks={"pl-fn": [{"guid": "fn-t1"}]},
        all_tracks=[
            {"guid": "fn-t1", "title": "T1", "artists": [{"name": "A"}], "audioSpec": {"path": "/vol2/音乐/A/T1.flac"}},
            {"guid": "fn-t2", "title": "T2", "artists": [{"name": "B"}], "audioSpec": {"path": "/vol2/音乐/B/T2.flac"}},
        ],
    )

    res = fnmusic.sync_fnmusic_playlist(state, client, playlist_name="FN", remove_missing=False, now=2000.0)
    assert res["success"] is True
    assert res["added"] == 0
    assert res["removed"] == 0
    assert client.removed_calls == []
    assert client.added_calls == []
    assert [t["guid"] for t in client.playlist_tracks["pl-fn"]] == ["fn-t1"]


def test_sync_fnmusic_unreachable_degrades_gracefully_without_leaking_secrets():
    fnmusic = load_fnmusic()
    secret_pw = "MySecretPass!99"
    secret_hash = hashlib.sha256(secret_pw.encode("utf-8")).hexdigest()
    secret_tok = "tok-live-abcdef"

    def broken_transport(method, url, headers, body, timeout):
        if url.endswith("/user/password-login"):
            return 200, {}, json.dumps({"code": 0, "data": {"userToken": secret_tok}})
        raise OSError(f"connection refused password={secret_pw} hash={secret_hash} music-token={secret_tok}")

    client = fnmusic.FnMusicClient("http://127.0.0.1:5999", "alice", secret_pw, transport=broken_transport)
    state = {
        "version": 2,
        "tracks": {
            "mid_1": {
                "status": "library",
                "present": True,
                "library_path": "/vol2/音乐/A/T1.flac",
                "song": {"mid": "mid_1", "title": "T1", "artists": ["A"]},
            }
        },
    }

    res = fnmusic.sync_fnmusic_playlist(state, client, playlist_name="FN", now=3000.0)
    assert res["success"] is False
    assert res["added"] == 0
    assert res["removed"] == 0
    assert res["matched"] == 0
    assert res["unmatched"] == 0
    assert res["error"]
    assert state["fnmusic"]["last_error"] == res["error"]
    # Existing state tracks must not be corrupted
    assert state["tracks"]["mid_1"]["status"] == "library"
    # Secrets must never appear in return value or persisted error
    for leaked in (secret_pw, secret_hash, secret_tok):
        assert leaked not in res["error"]
        assert leaked not in state["fnmusic"]["last_error"]


def test_sync_fnmusic_end_to_end_with_real_client_and_json_serializable_state():
    fnmusic = load_fnmusic()
    remote_playlists = []
    remote_playlist_tracks = {}
    all_tracks = [
        {"guid": "g-1", "title": "夜曲", "artists": [{"name": "周杰伦"}], "audioSpec": {"path": "/vol2/music/周杰伦/十一月的萧邦/夜曲.flac"}},
    ]
    scan_count = 0

    def transport(method, url, headers, body, timeout):
        nonlocal scan_count
        path = urlsplit(url).path
        qs = parse_qs(urlsplit(url).query)
        payload = json.loads(body.decode("utf-8")) if body else {}
        if path == "/music/api/v1/user/password-login":
            return 200, {}, json.dumps({"code": 0, "data": {"userToken": "tok-e2e"}})
        if path == "/music/api/v1/shared-library/scan-all":
            scan_count += 1
            return 200, {}, json.dumps({"code": 0, "data": {}})
        if path == "/music/api/v1/playlist/list":
            return 200, {}, json.dumps({"code": 0, "data": remote_playlists})
        if path == "/music/api/v1/playlist/create":
            pl = {"guid": "pl-e2e", "name": payload["name"], "trackCount": 0}
            remote_playlists.append(pl)
            remote_playlist_tracks["pl-e2e"] = []
            return 200, {}, json.dumps({"code": 0, "data": pl})
        if path == "/music/api/v1/track/playlist-detail/list":
            rows = remote_playlist_tracks.get(qs["playlistGUID"][0], [])
            return 200, {}, json.dumps({"code": 0, "data": {"list": rows, "total": len(rows)}})
        if path == "/music/api/v1/track/list":
            return 200, {}, json.dumps({"code": 0, "data": {"list": all_tracks, "total": len(all_tracks)}})
        if path == "/music/api/v1/playlist/add-track":
            for g in payload["trackGUIDs"]:
                remote_playlist_tracks[payload["guid"]].append({"guid": g})
            return 200, {}, json.dumps({"code": 0, "data": True})
        raise AssertionError(f"Unexpected {method} {url}")

    client = fnmusic.FnMusicClient("http://127.0.0.1:5666", "alice", "pw", transport=transport)
    state = {
        "version": 2,
        "tracks": {
            "qq1": {
                "status": "library",
                "present": True,
                "library_path": "/Volumes/NAS/music/周杰伦/十一月的萧邦/夜曲.flac",
                "song": {"mid": "qq1", "title": "夜曲", "artists": ["周杰伦"]},
            }
        },
    }

    res1 = fnmusic.sync_fnmusic_playlist(state, client, now=1000.0)
    res2 = fnmusic.sync_fnmusic_playlist(state, client, now=2000.0)
    assert res1["success"] is True and res1["added"] == 1
    assert res2["success"] is True and res2["added"] == 0
    assert scan_count == 2  # now=2000.0 > 1000.0 + 60s
    # State must remain purely JSON-serializable for MoviePilot persistence
    roundtrip = json.loads(json.dumps(state))
    assert roundtrip["fnmusic"]["pushed_guids"]["pl-e2e"] == ["g-1"]
    assert roundtrip["tracks"]["qq1"]["fnmusic_synced"] is True


def test_private_host_detection_and_preserve_post_redirect():
    fnmusic = load_fnmusic()
    assert fnmusic._is_private_or_local_host("http://172.100.0.1:5666/music/api/v1/user/password-login") is True
    assert fnmusic._is_private_or_local_host("https://192.168.100.31:5667/music/") is True
    assert fnmusic._is_private_or_local_host("http://localhost:5666") is True
    assert fnmusic._is_private_or_local_host("https://nas.local:5667") is True
    assert fnmusic._is_private_or_local_host("https://music.example.com/music/") is False

    import urllib.request

    handler = fnmusic._PreserveMethodRedirectHandler()
    orig_req = urllib.request.Request(
        "http://172.100.0.1:5666/music/api/v1/user/password-login",
        data=b'{"username":"u"}',
        headers={"Content-Type": "application/json", "authx": "nonce=1&timestamp=2&sign=abc"},
        method="POST",
    )
    redirected = handler.redirect_request(
        orig_req,
        None,
        302,
        "Found",
        {},
        "https://172.100.0.1:5667/music/api/v1/user/password-login",
    )
    assert redirected is not None
    assert redirected.get_method() == "POST"
    assert redirected.data == b'{"username":"u"}'
    assert redirected.get_header("Authx") == "nonce=1&timestamp=2&sign=abc"
    assert redirected.full_url == "https://172.100.0.1:5667/music/api/v1/user/password-login"

def test_match_fnmusic_track_handles_traditional_chinese_and_bilingual_artist_tags():
    fnmusic = load_fnmusic()
    tracks = [
        {
            "guid": "fn-jay-trad",
            "title": "一路向北",
            "artists": [{"name": "周杰倫 (Jay Chou)"}],
            "audioSpec": {"path": "/vol2/音乐/周杰伦/11月的萧邦 (2005)/12 - 一路向北.flac"},
        },
        {
            "guid": "fn-wubai",
            "title": "白鴿",
            "artists": [{"name": "伍佰"}],
            "audioSpec": {"path": "/vol2/音乐/伍佰/白鸽/01 - 白鸽.flac"},
        },
        {
            "guid": "fn-gem",
            "title": "泡沫",
            "artists": [{"name": "邓紫棋"}],
            "audioSpec": {"path": "/vol2/音乐/邓紫棋/Xposed/01 - 泡沫.flac"},
        },
    ]
    index = fnmusic.FeiniuTrackIndex(tracks)
    assert index.match({"title": "一路向北", "artists": ["周杰伦"]}) == "fn-jay-trad"
    assert index.match({"title": "白鸽", "artists": ["伍佰 & China Blue"]}) == "fn-wubai"
    assert index.match({"title": "泡沫", "artists": ["G.E.M.邓紫棋"]}) == "fn-gem"


def test_match_fnmusic_track_handles_soundtrack_dash_subtitles_artist_prefix_and_kanji():
    fnmusic = load_fnmusic()
    tracks = [
        {"guid": "fn-yonezu", "title": "Lemon", "artists": [{"name": "米津玄师"}]},
        {"guid": "fn-mika", "title": "僕が死のうと思ったのは - From THE FIRST TAKE", "artists": [{"name": "中岛美嘉"}]},
        {"guid": "fn-karen", "title": "这世界那么多人 - 电影《我要我们在一起》主题曲", "artists": [{"name": "莫文蔚"}]},
        {"guid": "fn-beyond", "title": '不再犹豫 - 电影"Beyond 日记"插曲', "artists": [{"name": "Beyond"}]},
        {"guid": "fn-delacey", "title": "Delacey-Dream It Possible", "artists": [{"name": "Delacey"}]},
    ]
    index = fnmusic.FeiniuTrackIndex(tracks)
    assert index.match({"title": "Lemon", "artists": ["米津玄師"]}) == "fn-yonezu"
    assert index.match({"title": "僕が死のうと思ったのは", "artists": ["中島美嘉"]}) == "fn-mika"
    assert index.match({"title": "这世界那么多人", "artists": ["莫文蔚"]}) == "fn-karen"
    assert index.match({"title": "不再犹豫", "artists": ["Beyond"]}) == "fn-beyond"
    assert index.match({"title": "Dream It Possible", "artists": ["Delacey"]}) == "fn-delacey"
    # Artist mismatch MUST still be rejected even when title matches
    assert index.match({"title": "Lemon", "artists": ["Other Artist"]}) is None
