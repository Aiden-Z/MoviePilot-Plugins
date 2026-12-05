import hashlib
import importlib.util
import json
import sys
import threading
import time
from copy import deepcopy
from pathlib import Path
from types import ModuleType, SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

ROOT = Path(__file__).parents[3] / "plugins.v3/fnmusicplaylistsync"


class _DummyEventManager:
    def register(self, *_args, **_kwargs):
        def decorator(func):
            return func

        return decorator


def _build_sdk_stubs(monkeypatch):
    """Install minimal isolated stubs for MoviePilot SDK and mutagen so real __init__.py loads."""
    class _PluginBase:
        def __init__(self):
            self._store = {}
            self._data_path = Path("/tmp/qqmusic_test_unused")

        def get_data(self, key):
            return deepcopy(self._store.get(key))

        def save_data(self, key, value):
            self._store[key] = deepcopy(value)

        def get_data_path(self):
            return self._data_path

    class _SubscribeChain:
        def add(self, **_kwargs):
            return None, "not mocked"

    class _DownloadChain:
        def _resolve_media_download_dir(self, **_kwargs):
            return "local", None, "not configured"

    class _TransferChain:
        def do_transfer(self, **_kwargs):
            return False, "not mocked"

    class _MediaType:
        MUSIC = "音乐"
        MOVIE = "电影"
        TV = "电视剧"

    class _ChainEventType:
        TransferIntercept = "TransferIntercept"
        ResourceDownload = "ResourceDownload"

    class _EventType:
        TransferComplete = "transfer.complete"
        PluginAction = "plugin.action"

    class _MutagenError(Exception):
        pass

    app_pkg = ModuleType("app")
    app_chain = ModuleType("app.chain")
    app_chain_sub = ModuleType("app.chain.subscribe")
    app_chain_sub.SubscribeChain = _SubscribeChain
    app_chain_dl = ModuleType("app.chain.download")
    app_chain_dl.DownloadChain = _DownloadChain
    app_chain_tr = ModuleType("app.chain.transfer")
    app_chain_tr.TransferChain = _TransferChain

    app_schemas = ModuleType("app.schemas")
    app_schemas.FileItem = lambda **kw: SimpleNamespace(**kw)
    app_schemas_types = ModuleType("app.schemas.types")
    app_schemas_types.ChainEventType = _ChainEventType
    app_schemas_types.EventType = _EventType
    app_schemas_types.MediaSource = str
    app_schemas_types.MediaType = _MediaType

    app_sdk = ModuleType("app.sdk")
    app_sdk_events = ModuleType("app.sdk.events")
    app_sdk_events.eventmanager = _DummyEventManager()
    app_sdk_logging = ModuleType("app.sdk.logging")
    app_sdk_logging.logger = SimpleNamespace(
        info=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        error=lambda *a, **k: None,
        debug=lambda *a, **k: None,
    )
    app_sdk_media = ModuleType("app.sdk.media")
    app_sdk_media.MetaMusic = lambda **kw: SimpleNamespace(**kw)
    app_sdk_media.MusicInfo = lambda **kw: SimpleNamespace(type="音乐", **kw)
    app_sdk_net = ModuleType("app.sdk.network")
    app_sdk_net.RequestUtils = lambda **_kw: SimpleNamespace(get_res=lambda *a, **k: None, post_res=lambda *a, **k: None)
    app_sdk_net.SecurityUtils = SimpleNamespace(sign_url=lambda u: u)
    app_sdk_plugin = ModuleType("app.sdk.plugin")
    app_sdk_plugin._PluginBase = _PluginBase
    app_sdk_queries = ModuleType("app.sdk.queries")
    empty_page = SimpleNamespace(items=[], has_next=False)
    app_sdk_queries.list_subscriptions = lambda *_a, **_k: empty_page
    app_sdk_queries.list_subscription_history = lambda *_a, **_k: empty_page
    app_sdk_queries.list_transfer_history = lambda *_a, **_k: empty_page
    app_sdk_sched = ModuleType("app.sdk.scheduler")
    app_sdk_sched.add_plugin_once_job = lambda *_a, **_k: True
    app_sdk_services = ModuleType("app.sdk.services")
    app_sdk_services.DownloaderHelper = lambda: SimpleNamespace(get_configs=lambda: {}, get_service=lambda **_k: None)

    app_app = ModuleType("app.application")
    app_app_cfg = ModuleType("app.application.configuration")
    app_app_cfg.get_configured_system_config = lambda: SimpleNamespace(get=lambda _k: {})
    app_app_dir = ModuleType("app.application.directory")
    app_app_dir.DirectoryHelper = lambda: SimpleNamespace(
        get_download_dir_by_task_path=lambda **_k: None,
        get_dir=lambda *_a, **_k: None,
    )

    mutagen_mod = ModuleType("mutagen")
    mutagen_mod.File = lambda *_a, **_k: None
    mutagen_mod.MutagenError = _MutagenError

    stubs = {
        "app": app_pkg,
        "app.chain": app_chain,
        "app.chain.subscribe": app_chain_sub,
        "app.chain.download": app_chain_dl,
        "app.chain.transfer": app_chain_tr,
        "app.schemas": app_schemas,
        "app.schemas.types": app_schemas_types,
        "app.sdk": app_sdk,
        "app.sdk.events": app_sdk_events,
        "app.sdk.logging": app_sdk_logging,
        "app.sdk.media": app_sdk_media,
        "app.sdk.network": app_sdk_net,
        "app.sdk.plugin": app_sdk_plugin,
        "app.sdk.queries": app_sdk_queries,
        "app.sdk.scheduler": app_sdk_sched,
        "app.sdk.services": app_sdk_services,
        "app.application": app_app,
        "app.application.configuration": app_app_cfg,
        "app.application.directory": app_app_dir,
        "mutagen": mutagen_mod,
    }
    for name, mod in stubs.items():
        monkeypatch.setitem(sys.modules, name, mod)


@pytest.fixture
def load_plugin(monkeypatch, tmp_path):
    """Load the real FnMusicPlaylistSync plugin module inside isolated sys.modules."""
    _build_sdk_stubs(monkeypatch)
    app_plugins = ModuleType("app.plugins")
    monkeypatch.setitem(sys.modules, "app.plugins", app_plugins)

    pkg_name = "app.plugins.fnmusicplaylistsync"
    spec = importlib.util.spec_from_file_location(
        pkg_name,
        ROOT / "__init__.py",
        submodule_search_locations=[str(ROOT)],
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, pkg_name, module)
    spec.loader.exec_module(module)

    def make(config=None, *, data_dir=None):
        plugin = module.FnMusicPlaylistSync()
        plugin._store = {}
        plugin._data_path = data_dir or (tmp_path / "plugin_data")
        plugin._data_path.mkdir(parents=True, exist_ok=True)
        plugin.init_plugin(config or {})
        return plugin

    return module, make


def _make_fake_fnmusic_transport(all_tracks, *, playlists=None, token="tok-fn-secret", broken=False):
    remote_playlists = list(playlists or [])
    remote_tracks = {pl["guid"]: [] for pl in remote_playlists}
    calls = []

    def transport(method, url, headers, body, timeout):
        parsed = urlsplit(url)
        qs = parse_qs(parsed.query)
        payload = json.loads(body.decode("utf-8")) if body else {}
        calls.append((method, parsed.path, payload))
        if broken:
            raise OSError(f"connection refused music-token={token} password=SuperSecretFnPass!")
        if parsed.path == "/music/api/v1/user/password-login":
            return 200, {}, json.dumps({"code": 0, "data": {"userToken": token}})
        if parsed.path == "/music/api/v1/shared-library/scan-all":
            return 200, {}, json.dumps({"code": 0, "data": {}})
        if parsed.path == "/music/api/v1/playlist/list":
            return 200, {}, json.dumps({"code": 0, "data": remote_playlists})
        if parsed.path == "/music/api/v1/playlist/create":
            pl = {"guid": f"pl-{len(remote_playlists) + 1}", "name": payload["name"], "trackCount": 0}
            remote_playlists.append(pl)
            remote_tracks[pl["guid"]] = []
            return 200, {}, json.dumps({"code": 0, "data": pl})
        if parsed.path == "/music/api/v1/track/playlist-detail/list":
            rows = remote_tracks.get(qs["playlistGUID"][0], [])
            return 200, {}, json.dumps({"code": 0, "data": {"list": rows, "total": len(rows)}})
        if parsed.path == "/music/api/v1/track/list":
            return 200, {}, json.dumps({"code": 0, "data": {"list": all_tracks, "total": len(all_tracks)}})
        if parsed.path == "/music/api/v1/playlist/add-track":
            for guid in payload["trackGUIDs"]:
                remote_tracks[payload["guid"]].append({"guid": guid})
            return 200, {}, json.dumps({"code": 0, "data": True})
        raise AssertionError(f"Unexpected request: {method} {url}")

    return transport, remote_playlists, remote_tracks, calls


def test_dry_run_with_fnmusic_enabled_creates_zero_subscriptions_and_syncs_library_to_fn(load_plugin, monkeypatch, tmp_path):
    module, make = load_plugin
    assert module.FnMusicPlaylistSync.plugin_version == "1.0.2"

    lib_dir = tmp_path / "library"
    track_dir = lib_dir / "周杰伦" / "叶惠美"
    track_dir.mkdir(parents=True)
    audio_file = track_dir / "01 - 以父之名.flac"
    audio_file.write_bytes(b"fake-flac")
    ne_dir = lib_dir / "陈奕迅" / "U87"
    ne_dir.mkdir(parents=True)
    ne_file = ne_dir / "01 - 浮夸.flac"
    ne_file.write_bytes(b"fake-flac")

    class _Tags(dict):
        @property
        def tags(self):
            return self

    def fake_audio(path, **_kwargs):
        if Path(path).name.startswith("01 - 以父之名"):
            return _Tags(title=["以父之名"], artist=["周杰伦"])
        if Path(path).name.startswith("01 - 浮夸"):
            return _Tags(title=["浮夸"], artist=["陈奕迅"])
        return None

    monkeypatch.setattr(module, "AudioFile", fake_audio)

    subscribe_calls = []
    monkeypatch.setattr(
        module,
        "SubscribeChain",
        lambda: SimpleNamespace(
            add=lambda **kw: subscribe_calls.append(kw) or (1, ""),
            subscription_repository=SimpleNamespace(get=lambda _sid: None, delete=lambda _sid: None),
            subscription_search_repository=SimpleNamespace(enqueue=lambda **_kw: None),
        ),
    )

    transport, remote_playlists, remote_tracks, _ = _make_fake_fnmusic_transport(
        all_tracks=[
            {
                "guid": "fn-qq-1",
                "title": "以父之名",
                "artists": [{"name": "周杰伦"}],
                "audioSpec": {"path": "/vol2/EmbyStorage/音乐/周杰伦/叶惠美/01 - 以父之名.flac"},
            },
            {
                "guid": "fn-ne-1",
                "title": "浮夸",
                "artists": [{"name": "陈奕迅"}],
                "audioSpec": {"path": "/vol2/EmbyStorage/音乐/陈奕迅/U87/01 - 浮夸.flac"},
            },
        ]
    )
    monkeypatch.setattr(module.fnmusic if hasattr(module, "fnmusic") else sys.modules["app.plugins.fnmusicplaylistsync.fnmusic"], "_default_transport", transport)

    plugin = make(
        {
            "enabled": True,
            "dry_run": True,
            "playlist_urls": "1001",
            "netease_playlist_urls": "2002",
            "library_path": str(lib_dir),
            "fnmusic_enabled": True,
            "fnmusic_host": "http://127.0.0.1:5666",
            "fnmusic_username": "alice",
            "fnmusic_password": "SuperSecretFnPass!",
            "fnmusic_playlist_name": "FN",
        }
    )
    plugin._resolved_settings = lambda: {
        "downloader": "QB",
        "save_path": str(tmp_path / "dl"),
        "download_storage": "local",
        "library_path": str(lib_dir),
        "library_storage": "local",
        "transfer_type": "link",
        "follow_mp": {"downloader": False, "save_path": False, "library_path": False},
        "error": "",
    }

    snapshots = {
        "1001": {
            "id": "1001",
            "title": "QQ FN",
            "total": 2,
            "songs": [
                {"mid": "qq0001", "id": 1, "source": "qqmusic", "source_id": "qq0001", "title": "以父之名", "artists": ["周杰伦"]},
                {"mid": "qq0002", "id": 2, "source": "qqmusic", "source_id": "qq0002", "title": "缺失歌曲", "artists": ["周杰伦"]},
            ],
        },
        "netease:2002": {
            "id": "netease:2002",
            "title": "NetEase FN",
            "source": "netease",
            "total": 1,
            "songs": [
                {"mid": "netease:10", "id": 10, "source": "netease", "source_id": "10", "title": "浮夸", "artists": ["陈奕迅"]},
            ],
            "member_ids": ["netease:10"],
        },
    }
    plugin._fetch_playlists = lambda _pids: (snapshots, {})

    res = plugin.sync()
    assert res["success"] is True
    assert res["dry_run"] is True
    assert subscribe_calls == []
    assert res["library"] == 2
    assert res["fnmusic_synced"] == 2
    assert len(remote_playlists) == 1
    assert remote_playlists[0]["name"] == "FN"
    assert [t["guid"] for t in remote_tracks[remote_playlists[0]["guid"]]] == ["fn-qq-1", "fn-ne-1"]
    saved_state = plugin.get_data(plugin.STATE_KEY)
    assert saved_state["tracks"]["qq0001"]["status"] == "library"
    assert saved_state["tracks"]["qq0001"]["fnmusic_synced"] is True
    assert saved_state["tracks"]["netease:10"]["status"] == "library"
    assert saved_state["tracks"]["netease:10"]["fnmusic_synced"] is True
    assert saved_state["tracks"]["qq0002"]["status"] == "pending"


def test_bounded_subscribe_respects_batch_limit_active_cap_and_site_scoping(load_plugin, monkeypatch, tmp_path):
    module, make = load_plugin
    subscribe_calls = []
    next_sid = [100]
    active_subs = []

    def add_sub(**kw):
        subscribe_calls.append(kw)
        next_sid[0] += 1
        active_subs.append(SimpleNamespace(id=next_sid[0], media_source=kw["media_source"], media_id=kw["media_id"], last_search=None))
        return next_sid[0], ""

    def list_subs(_filters, _req):
        return SimpleNamespace(items=list(active_subs), has_next=False)

    monkeypatch.setattr(module, "list_subscriptions", list_subs)
    monkeypatch.setattr(module, "list_subscription_history", lambda *_a, **_k: SimpleNamespace(items=[], has_next=False))
    monkeypatch.setattr(
        module,
        "SubscribeChain",
        lambda: SimpleNamespace(
            add=add_sub,
            subscription_repository=SimpleNamespace(get=lambda _sid: None, delete=lambda _sid: None),
            subscription_search_repository=SimpleNamespace(
                enqueue=lambda **kw: SimpleNamespace(
                    created_count=len(kw["subscription_ids"]),
                    coalesced_count=0,
                    batch=SimpleNamespace(batch_id="b1"),
                )
            ),
            resume_search_queue=lambda **_kw: None,
        ),
    )

    plugin = make(
        {
            "enabled": True,
            "dry_run": False,
            "playlist_urls": "1001",
            "max_active_subscriptions": 20,
            "batch_limit": 10,
            "subscribe_sites": [2, 6],
            "give_up_days": 3,
            "immediate_search": False,
        }
    )
    plugin._resolved_settings = lambda: {
        "downloader": "QB",
        "save_path": str(tmp_path / "dl"),
        "download_storage": "local",
        "library_path": "",
        "library_storage": "local",
        "transfer_type": "link",
        "follow_mp": {"downloader": False, "save_path": False, "library_path": False},
        "error": "",
    }
    plugin.maintain_downloads = lambda: {"success": True}

    songs = [
        {"mid": f"qq{i:04d}", "id": i, "source": "qqmusic", "source_id": f"qq{i:04d}", "title": f"Song {i}", "artists": ["Singer"]}
        for i in range(1, 26)
    ]
    plugin._fetch_playlists = lambda _pids: ({"1001": {"id": "1001", "title": "Test", "total": 25, "songs": songs}}, {})

    # Sync 1: active=0 -> capped at batch_limit=10, sites=[2, 6]
    res1 = plugin.sync()
    assert res1["success"] is True
    assert res1["created"] == 10
    assert len(subscribe_calls) == 10
    assert all(call["sites"] == [2, 6] for call in subscribe_calls)
    assert all(call["best_version"] == 0 for call in subscribe_calls)

    # Sync 2: active=10 -> creates next 10 -> total active=20
    res2 = plugin.sync()
    assert res2["created"] == 10
    assert len(subscribe_calls) == 20

    # Sync 3: active=20 == max_active_subscriptions=20 -> budget is 0 -> MUST skip process_pending (0 created!)
    res3 = plugin.sync()
    assert res3["success"] is True
    assert res3["created"] == 0
    assert len(subscribe_calls) == 20


def test_status_and_page_data_never_expose_fnmusic_password_or_token(load_plugin, monkeypatch):
    module, make = load_plugin
    secret_pw = "UltraSecretFnPassword!88"
    secret_tok = "fn-token-xyz-999"

    transport, _, _, _ = _make_fake_fnmusic_transport([], token=secret_tok, broken=True)
    monkeypatch.setattr(sys.modules["app.plugins.fnmusicplaylistsync.fnmusic"], "_default_transport", transport)

    plugin = make(
        {
            "enabled": True,
            "dry_run": True,
            "playlist_urls": "1001",
            "fnmusic_enabled": True,
            "fnmusic_host": "http://127.0.0.1:5666",
            "fnmusic_username": "alice",
            "fnmusic_password": secret_pw,
            "fnmusic_playlist_name": "FN",
        }
    )
    plugin._resolved_settings = lambda: {"error": ""}
    plugin._downloader_status = lambda: {"name": "QB", "type": "qbittorrent", "supported": True, "available": True, "error": ""}
    plugin._fetch_playlists = lambda _pids: (
        {
            "1001": {
                "id": "1001",
                "title": "FN",
                "total": 2,
                "songs": [
                    {"mid": "qq0001", "id": 1, "source": "qqmusic", "source_id": "qq0001", "title": "Song", "artists": ["A"]},
                    {"mid": "qq0002", "id": 2, "source": "qqmusic", "source_id": "qq0002", "title": "Cold", "artists": ["A"]},
                ],
            }
        },
        {},
    )
    # Seed state with an error containing the secret token/password to ensure status() redacts it too.
    state = plugin.get_data(plugin.STATE_KEY) or {"version": 2, "tracks": {}}
    state["fnmusic"] = {
        "last_sync_at": 1700000000.0,
        "last_error": f"failed with password={secret_pw} music-token={secret_tok}",
    }
    state["tracks"]["qq0001"] = {
        "present": True,
        "status": "library",
        "fnmusic_synced": True,
        "song": {"mid": "qq0001", "title": "Song", "artists": ["A"]},
    }
    plugin.save_data(plugin.STATE_KEY, state)

    st = plugin.status()
    pg = plugin.page_data()

    for payload in (st, pg):
        serialized = json.dumps(payload, ensure_ascii=False)
        assert secret_pw not in serialized
        assert secret_tok not in serialized
        assert "fnmusic_password" not in serialized

    assert st["fnmusic_enabled"] is True
    assert st["fnmusic_configured"] is True
    assert st["fnmusic_playlist_name"] == "FN"
    assert st["fnmusic_last_sync"] == 1700000000.0
    assert st["fnmusic_synced"] == 1
    assert "[REDACTED]" in st["fnmusic_last_error"]


def test_transfer_complete_debounces_multiple_events_into_single_fnmusic_sync_and_stop_cancels(load_plugin, monkeypatch, tmp_path):
    module, make = load_plugin

    lib_dir = tmp_path / "library"
    lib_dir.mkdir(parents=True)
    audio_file = lib_dir / "01 - 晴天.flac"
    audio_file.write_bytes(b"audio")

    class _Tags(dict):
        @property
        def tags(self):
            return self

    monkeypatch.setattr(module, "AudioFile", lambda *_a, **_k: _Tags(title=["晴天"], artist=["周杰伦"]))

    transport, remote_playlists, remote_tracks, calls = _make_fake_fnmusic_transport(
        all_tracks=[
            {
                "guid": "fn-qt-1",
                "title": "晴天",
                "artists": [{"name": "周杰伦"}],
                "audioSpec": {"path": "/vol2/music/周杰伦/叶惠美/01 - 晴天.flac"},
            }
        ]
    )
    monkeypatch.setattr(sys.modules["app.plugins.fnmusicplaylistsync.fnmusic"], "_default_transport", transport)

    plugin = make(
        {
            "enabled": True,
            "dry_run": False,
            "library_path": str(lib_dir),
            "fnmusic_enabled": True,
            "fnmusic_host": "http://127.0.0.1:5666",
            "fnmusic_username": "alice",
            "fnmusic_password": "pw",
            "fnmusic_playlist_name": "FN",
        }
    )
    plugin._fnmusic_debounce_seconds = 0.08
    plugin._resolved_settings = lambda: {
        "downloader": "QB",
        "save_path": str(tmp_path / "dl"),
        "download_storage": "local",
        "library_path": str(lib_dir),
        "library_storage": "local",
        "transfer_type": "link",
        "follow_mp": {"downloader": False, "save_path": False, "library_path": False},
        "error": "",
    }
    plugin.save_data(
        plugin.STATE_KEY,
        {
            "version": 2,
            "tracks": {
                "qq0009": {
                    "present": True,
                    "status": "subscribed",
                    "subscription_id": 9,
                    "song": {"mid": "qq0009", "source": "qqmusic", "source_id": "qq0009", "title": "晴天", "artists": ["周杰伦"]},
                }
            },
        },
    )

    # Non-music transfer event should be ignored
    plugin.on_transfer_complete(SimpleNamespace(event_data={"type": "电影", "fileitem": SimpleNamespace(path="/movies/a.mkv")}))
    assert plugin._fnmusic_timer is None

    # Three rapid music transfer events within debounce window -> collapsed into one timer
    for _ in range(3):
        plugin.on_transfer_complete(
            SimpleNamespace(
                event_data={
                    "type": "音乐",
                    "mediainfo": SimpleNamespace(type="音乐", media_source="qqmusic", media_id="qq0009", music_type="recording"),
                    "fileitem": SimpleNamespace(path=str(audio_file)),
                }
            )
        )
    assert plugin._fnmusic_timer is not None

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if any(path == "/music/api/v1/playlist/add-track" for _, path, _ in calls):
            break
        time.sleep(0.02)

    add_calls = [payload for _, path, payload in calls if path == "/music/api/v1/playlist/add-track"]
    assert len(add_calls) == 1
    assert add_calls[0]["trackGUIDs"] == ["fn-qt-1"]
    state = plugin.get_data(plugin.STATE_KEY)
    assert state["tracks"]["qq0009"]["status"] == "library"
    assert state["tracks"]["qq0009"]["fnmusic_synced"] is True

    # Verify stop_service cancels a pending timer cleanly
    calls_before = len(calls)
    plugin.on_transfer_complete(SimpleNamespace(event_data={"type": "音乐", "fileitem": SimpleNamespace(path=str(audio_file))}))
    assert plugin._fnmusic_timer is not None
    plugin.stop_service()
    assert plugin._fnmusic_timer is None
    time.sleep(0.12)
    assert len(calls) == calls_before


def test_manual_api_endpoints_and_resilience_on_fnmusic_outage(load_plugin, monkeypatch, tmp_path):
    module, make = load_plugin
    transport, _, _, _ = _make_fake_fnmusic_transport([], broken=True)
    monkeypatch.setattr(sys.modules["app.plugins.fnmusicplaylistsync.fnmusic"], "_default_transport", transport)
    monkeypatch.setattr(
        module,
        "SubscribeChain",
        lambda: SimpleNamespace(
            add=lambda **_kw: (1, ""),
            subscription_repository=SimpleNamespace(get=lambda _sid: None, delete=lambda _sid: None),
            subscription_search_repository=SimpleNamespace(enqueue=lambda **_kw: None),
        ),
    )

    plugin = make(
        {
            "enabled": True,
            "dry_run": False,
            "playlist_urls": "1001",
            "fnmusic_enabled": True,
            "fnmusic_host": "http://127.0.0.1:5666",
            "fnmusic_username": "alice",
            "fnmusic_password": "SuperSecretFnPass!",
        }
    )
    plugin._resolved_settings = lambda: {
        "downloader": "QB",
        "save_path": str(tmp_path / "dl"),
        "download_storage": "local",
        "library_path": "",
        "library_storage": "local",
        "transfer_type": "link",
        "follow_mp": {"downloader": False, "save_path": False, "library_path": False},
        "error": "",
    }
    plugin.maintain_downloads = lambda: {"success": True}
    plugin._fetch_playlists = lambda _pids: (
        {
            "1001": {
                "id": "1001",
                "title": "FN",
                "total": 2,
                "songs": [
                    {"mid": "qq0001", "id": 1, "source": "qqmusic", "source_id": "qq0001", "title": "Song", "artists": ["A"]},
                    {"mid": "qq0002", "id": 2, "source": "qqmusic", "source_id": "qq0002", "title": "Cold", "artists": ["A"]},
                ],
            }
        },
        {},
    )
    plugin.save_data(
        plugin.STATE_KEY,
        {
            "version": 2,
            "tracks": {
                "qq0002": {
                    "present": True,
                    "status": "not_found",
                    "first_seen": 1000.0,
                    "not_found_at": 1000.0,
                    "attempts": 2,
                    "song": {"mid": "qq0002", "title": "Cold", "artists": ["A"]},
                }
            },
        },
    )

    routes = {route["path"]: route for route in plugin.get_api()}
    assert routes["/sync_fnmusic"]["methods"] == ["POST"]
    assert routes["/retry_not_found"]["methods"] == ["POST"]
    assert not any(route.get("allow_anonymous") for route in routes.values())

    # sync() must still succeed even when Feiniu Music is unreachable
    sync_res = plugin.sync()
    assert sync_res["success"] is True
    assert sync_res["fnmusic"]["success"] is False
    assert "SuperSecretFnPass!" not in sync_res["fnmusic"]["error"]

    # Manual sync_fnmusic returns degraded redacted error
    fn_res = plugin.sync_fnmusic()
    assert fn_res["success"] is False
    assert "SuperSecretFnPass!" not in fn_res["error"]

    # Manual retry_not_found resets not_found tracks to pending
    retry_res = plugin.retry_not_found()
    assert retry_res["success"] is True
    assert retry_res["reopened"] == 1
    assert plugin.get_data(plugin.STATE_KEY)["tracks"]["qq0002"]["status"] == "pending"


def test_sync_retires_stale_subs_preserves_inflight_and_reopens_after_cooldown(load_plugin, monkeypatch, tmp_path):
    module, make = load_plugin
    now = time.time()
    day = 86400

    deleted_sids = []
    subscribe_calls = []
    subs = {
        101: SimpleNamespace(id=101, media_source="qqmusic", media_id="stale", last_search="2026-12-01 00:00:00"),
        102: SimpleNamespace(id=102, media_source="qqmusic", media_id="inflight", last_search="2026-12-01 00:00:00"),
    }

    def add_sub(**kw):
        subscribe_calls.append(kw)
        return 201, ""

    def list_subs(_filters, _req):
        return SimpleNamespace(items=list(subs.values()), has_next=False)

    monkeypatch.setattr(module, "list_subscriptions", list_subs)
    monkeypatch.setattr(module, "list_subscription_history", lambda *_a, **_k: SimpleNamespace(items=[], has_next=False))
    monkeypatch.setattr(
        module,
        "SubscribeChain",
        lambda: SimpleNamespace(
            add=add_sub,
            subscription_repository=SimpleNamespace(
                get=lambda sid: subs.get(sid),
                delete=lambda sid: deleted_sids.append(sid) or subs.pop(sid, None),
            ),
            subscription_search_repository=SimpleNamespace(enqueue=lambda **_kw: None),
        ),
    )

    plugin = make(
        {
            "enabled": True,
            "dry_run": False,
            "playlist_urls": "1001",
            "max_active_subscriptions": 20,
            "batch_limit": 10,
            "subscribe_sites": "2, 6, 13",
            "give_up_days": 3,
            "not_found_cooldown_days": 7,
            "immediate_search": False,
        }
    )
    assert plugin._config["subscribe_sites"] == [2, 6, 13]
    plugin._resolved_settings = lambda: {
        "downloader": "QB",
        "save_path": str(tmp_path / "dl"),
        "download_storage": "local",
        "library_path": "",
        "library_storage": "local",
        "transfer_type": "link",
        "follow_mp": {"downloader": False, "save_path": False, "library_path": False},
        "error": "",
    }
    plugin.maintain_downloads = lambda: {"success": True}
    plugin._status_download_tasks = lambda _reg, _needed: {"h-inflight": {"success": True, "state": "downloading"}}

    plugin.save_data(
        "selected_downloads",
        {"h-inflight": {"downloader": "QB", "phase": "started", "matches": {"inflight": "01.flac"}}},
    )
    plugin.save_data(
        plugin.STATE_KEY,
        {
            "version": 2,
            "tracks": {
                "stale": {
                    "present": True,
                    "status": "subscribed",
                    "subscription_id": 101,
                    "first_seen": now - 5 * day,
                    "synced_at": now - 4 * day,
                    "song": {"mid": "stale", "source": "qqmusic", "source_id": "stale", "title": "Stale", "artists": ["A"]},
                },
                "inflight": {
                    "present": True,
                    "status": "subscribed",
                    "subscription_id": 102,
                    "first_seen": now - 5 * day,
                    "synced_at": now - 4 * day,
                    "song": {"mid": "inflight", "source": "qqmusic", "source_id": "inflight", "title": "InFlight", "artists": ["B"]},
                },
                "cooled": {
                    "present": True,
                    "status": "not_found",
                    "first_seen": now - 15 * day,
                    "not_found_at": now - 10 * day,
                    "attempts": 2,
                    "song": {"mid": "cooled", "source": "qqmusic", "source_id": "cooled", "title": "Cooled", "artists": ["C"]},
                },
            },
        },
    )
    plugin._fetch_playlists = lambda _pids: (
        {
            "1001": {
                "id": "1001",
                "title": "FN",
                "total": 3,
                "songs": [
                    {"mid": "stale", "id": 1, "source": "qqmusic", "source_id": "stale", "title": "Stale", "artists": ["A"]},
                    {"mid": "inflight", "id": 2, "source": "qqmusic", "source_id": "inflight", "title": "InFlight", "artists": ["B"]},
                    {"mid": "cooled", "id": 3, "source": "qqmusic", "source_id": "cooled", "title": "Cooled", "artists": ["C"]},
                ],
            }
        },
        {},
    )

    res = plugin.sync()
    assert res["success"] is True
    assert deleted_sids == [101]
    assert res["retired"] == 1
    assert res["reopened"] == 1
    assert res["created"] == 1
    assert len(subscribe_calls) == 1
    assert subscribe_calls[0]["media_id"] == "cooled"
    assert subscribe_calls[0]["sites"] == [2, 6, 13]

    state = plugin.get_data(plugin.STATE_KEY)
    assert state["tracks"]["stale"]["status"] == "not_found"
    assert state["tracks"]["inflight"]["status"] == "subscribed"
    assert state["tracks"]["cooled"]["status"] == "subscribed"


def test_zero_guardrail_values_preserved_and_empty_sites_passes_none(load_plugin, monkeypatch, tmp_path):
    module, make = load_plugin
    subscribe_calls = []
    monkeypatch.setattr(
        module,
        "SubscribeChain",
        lambda: SimpleNamespace(
            add=lambda **kw: subscribe_calls.append(kw) or (len(subscribe_calls), ""),
            subscription_repository=SimpleNamespace(get=lambda _sid: None, delete=lambda _sid: None),
            subscription_search_repository=SimpleNamespace(enqueue=lambda **_kw: None),
        ),
    )

    plugin = make(
        {
            "enabled": True,
            "dry_run": False,
            "playlist_urls": "1001",
            "max_active_subscriptions": 0,
            "batch_limit": 0,
            "give_up_days": 0,
            "not_found_cooldown_days": 0,
            "subscribe_sites": "",
            "immediate_search": False,
        }
    )
    assert plugin._config["max_active_subscriptions"] == 0
    assert plugin._config["batch_limit"] == 0
    assert plugin._config["give_up_days"] == 0
    assert plugin._config["subscribe_sites"] == []

    plugin._resolved_settings = lambda: {
        "downloader": "QB",
        "save_path": str(tmp_path / "dl"),
        "download_storage": "local",
        "library_path": "",
        "library_storage": "local",
        "transfer_type": "link",
        "follow_mp": {"downloader": False, "save_path": False, "library_path": False},
        "error": "",
    }
    plugin.maintain_downloads = lambda: {"success": True}
    plugin._fetch_playlists = lambda _pids: (
        {
            "1001": {
                "id": "1001",
                "title": "FN",
                "total": 2,
                "songs": [
                    {"mid": "qq0001", "id": 1, "source": "qqmusic", "source_id": "qq0001", "title": "S1", "artists": ["A"]},
                    {"mid": "qq0002", "id": 2, "source": "qqmusic", "source_id": "qq0002", "title": "S2", "artists": ["B"]},
                ],
            }
        },
        {},
    )
    res = plugin.sync()
    assert res["success"] is True
    assert res["created"] == 2
    assert all(call["sites"] is None for call in subscribe_calls)


def test_maintain_subscriptions_isolates_delete_errors_checks_ownership_and_clears_download_errors(load_plugin, monkeypatch, tmp_path):
    module, make = load_plugin
    now = time.time()
    day = 86400
    secret_pw = "SuperSecretDeleteErr!42"
    secret_hash = hashlib.sha256(secret_pw.encode("utf-8")).hexdigest()

    warnings = []
    monkeypatch.setattr(module.logger, "warning", lambda msg, *_a, **_k: warnings.append(str(msg)))

    deleted_sids = []
    subscribe_calls = []
    subs = {
        101: SimpleNamespace(id=101, music_type="recording", best_version=0, media_source="qqmusic", media_id="err_del", last_search="2026-12-01"),
        102: SimpleNamespace(id=102, music_type="recording", best_version=1, media_source="qqmusic", media_id="wash_sub", last_search="2026-12-01"),
        103: SimpleNamespace(id=103, music_type="recording", best_version=0, media_source="qqmusic", media_id="retire_ok", last_search="2026-12-01"),
    }

    def delete_sub(sid):
        if sid == 101:
            raise RuntimeError(f"delete boom password={secret_pw} hash={secret_hash}")
        deleted_sids.append(sid)
        subs.pop(sid, None)

    monkeypatch.setattr(module, "list_subscriptions", lambda *_a, **_k: SimpleNamespace(items=list(subs.values()), has_next=False))
    monkeypatch.setattr(module, "list_subscription_history", lambda *_a, **_k: SimpleNamespace(items=[], has_next=False))
    monkeypatch.setattr(
        module,
        "SubscribeChain",
        lambda: SimpleNamespace(
            add=lambda **kw: subscribe_calls.append(kw) or (202, ""),
            subscription_repository=SimpleNamespace(get=lambda sid: subs.get(sid), delete=delete_sub),
            subscription_search_repository=SimpleNamespace(enqueue=lambda **_kw: None),
        ),
    )

    plugin = make(
        {
            "enabled": True,
            "dry_run": False,
            "playlist_urls": "1001",
            "give_up_days": 3,
            "not_found_cooldown_days": 7,
            "immediate_search": False,
            "fnmusic_password": secret_pw,
        }
    )
    plugin._resolved_settings = lambda: {
        "downloader": "QB",
        "save_path": str(tmp_path / "dl"),
        "download_storage": "local",
        "library_path": "",
        "library_storage": "local",
        "transfer_type": "link",
        "follow_mp": {"downloader": False, "save_path": False, "library_path": False},
        "error": "",
    }
    plugin.maintain_downloads = lambda: {"success": True}

    plugin.save_data(
        "download_errors",
        {
            "retire_ok": {"at": now - day, "reason": "下载器暂不可用"},
            "cooled": {"at": now - day, "reason": "下载提交失败"},
            "keep_other": {"at": now - day, "reason": "保留其他错误"},
        },
    )
    plugin.save_data(
        plugin.STATE_KEY,
        {
            "version": 2,
            "tracks": {
                "err_del": {
                    "present": True,
                    "status": "subscribed",
                    "subscription_id": 101,
                    "first_seen": now - 5 * day,
                    "synced_at": now - 4 * day,
                    "song": {"mid": "err_del", "source": "qqmusic", "source_id": "err_del", "title": "ErrDel", "artists": ["A"]},
                },
                "wash_sub": {
                    "present": True,
                    "status": "subscribed",
                    "subscription_id": 102,
                    "first_seen": now - 5 * day,
                    "synced_at": now - 4 * day,
                    "song": {"mid": "wash_sub", "source": "qqmusic", "source_id": "wash_sub", "title": "Wash", "artists": ["B"]},
                },
                "retire_ok": {
                    "present": True,
                    "status": "subscribed",
                    "subscription_id": 103,
                    "first_seen": now - 5 * day,
                    "synced_at": now - 4 * day,
                    "song": {"mid": "retire_ok", "source": "qqmusic", "source_id": "retire_ok", "title": "RetireOk", "artists": ["C"]},
                },
                "cooled": {
                    "present": True,
                    "status": "not_found",
                    "first_seen": now - 15 * day,
                    "not_found_at": now - 10 * day,
                    "attempts": 2,
                    "song": {"mid": "cooled", "source": "qqmusic", "source_id": "cooled", "title": "Cooled", "artists": ["D"]},
                },
            },
        },
    )
    plugin._fetch_playlists = lambda _pids: (
        {
            "1001": {
                "id": "1001",
                "title": "FN",
                "total": 5,
                "songs": [
                    {"mid": "err_del", "id": 1, "source": "qqmusic", "source_id": "err_del", "title": "ErrDel", "artists": ["A"]},
                    {"mid": "wash_sub", "id": 2, "source": "qqmusic", "source_id": "wash_sub", "title": "Wash", "artists": ["B"]},
                    {"mid": "retire_ok", "id": 3, "source": "qqmusic", "source_id": "retire_ok", "title": "RetireOk", "artists": ["C"]},
                    {"mid": "cooled", "id": 4, "source": "qqmusic", "source_id": "cooled", "title": "Cooled", "artists": ["D"]},
                    {"mid": "keep_other", "id": 5, "source": "qqmusic", "source_id": "keep_other", "title": "New", "artists": ["E"]},
                ],
            }
        },
        {},
    )

    res = plugin.sync()
    assert res["success"] is True
    assert res["retired"] == 1
    assert res["reopened"] == 1
    assert res["created"] == 2  # cooled + keep_other
    assert deleted_sids == [103]
    assert any("err_del" in w and "101" in w for w in warnings)
    for w in warnings:
        assert secret_pw not in w
        assert secret_hash not in w

    saved_state = plugin.get_data(plugin.STATE_KEY)
    assert saved_state["tracks"]["err_del"]["status"] == "subscribed"
    assert saved_state["tracks"]["wash_sub"]["status"] == "subscribed"
    assert saved_state["tracks"]["retire_ok"]["status"] == "not_found"

    dl_errors = plugin.get_data("download_errors") or {}
    assert "retire_ok" not in dl_errors
    assert "cooled" not in dl_errors
    assert "keep_other" in dl_errors

    # Manual retry_not_found also clears stale download_errors for reopened tracks
    plugin.save_data("download_errors", {"retire_ok": {"at": now, "reason": "stale"}})
    retry_res = plugin.retry_not_found()
    assert retry_res["reopened"] == 1
    assert "retire_ok" not in (plugin.get_data("download_errors") or {})


def test_safety_and_symmetry_guards_dry_run_stop_secret_hash_event_dict_and_form(load_plugin, monkeypatch):
    module, make = load_plugin
    secret_pw = "HashGuardSecret!99"
    secret_hash = hashlib.sha256(secret_pw.encode("utf-8")).hexdigest()

    plugin = make(
        {
            "enabled": True,
            "dry_run": True,
            "playlist_urls": "1001",
            "fnmusic_enabled": True,
            "fnmusic_host": "http://127.0.0.1:5666",
            "fnmusic_username": "alice",
            "fnmusic_password": secret_pw,
        }
    )

    # 1) _fnmusic_secrets includes sha256 password hash and client._password_hash
    client = plugin._create_fnmusic_client()
    secrets = plugin._fnmusic_secrets()
    assert secret_pw in secrets
    assert secret_hash in secrets
    assert client._password_hash in secrets

    # 2) dry_run + fnmusic_enabled checks _stop before marking/running _sync_fnmusic_state
    fn_calls = []
    plugin._sync_fnmusic_state = lambda **kw: fn_calls.append(kw) or {"success": True}
    plugin._fetch_playlists = lambda _pids: (
        {
            "1001": {
                "id": "1001",
                "title": "FN",
                "total": 1,
                "songs": [{"mid": "qq1", "id": 1, "source": "qqmusic", "source_id": "qq1", "title": "Song", "artists": ["A"]}],
            }
        },
        {},
    )

    def stop_during_index():
        plugin._stop.set()
        return {("song", "a"): "/music/song.flac"}

    plugin._library_index = stop_during_index
    dry_res = plugin.sync()
    assert dry_res["success"] is True
    assert dry_res["dry_run"] is True
    assert fn_calls == []
    assert "fnmusic" not in dry_res

    # 3) _is_music_transfer_event handles dict-based mediainfo uniformly via _event_field
    assert plugin._is_music_transfer_event(SimpleNamespace(event_data={"mediainfo": {"media_source": "qqmusic"}})) is True
    assert plugin._is_music_transfer_event(SimpleNamespace(event_data={"mediainfo": {"type": "音乐"}})) is True
    assert plugin._is_music_transfer_event(SimpleNamespace(event_data={"mediainfo": {"media_source": "tmdb", "type": "电影"}})) is False

    # 4) get_form removes editable fnmusic_remove_missing switch while keeping internal default
    form, defaults = plugin.get_form()
    serialized_form = json.dumps(form, ensure_ascii=False)
    assert "fnmusic_remove_missing" not in serialized_form
    assert "只增不删" in serialized_form
    assert defaults["fnmusic_remove_missing"] is False


def test_submit_selected_accepts_mp_v330_extra_kwargs(load_plugin):
    """MoviePilot v3.3.0 passes user_specified and task_hashes to _submit_prepared_download."""
    import inspect

    module, _ = load_plugin
    sig = inspect.signature(module.FnMusicPlaylistSync._submit_selected)
    assert any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
