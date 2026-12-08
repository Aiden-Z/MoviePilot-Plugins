"""End-to-end integration tests for FnMusicPlaylistSync v2.0.0 clean architecture."""

import importlib.util
import sys
import time
from copy import deepcopy
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).parents[3] / "plugins.v3/fnmusicplaylistsync"


class _DummyEventManager:
    def __init__(self):
        self.registered = []

    def register(self, event_type, *_args, **_kwargs):
        def decorator(func):
            self.registered.append((event_type, func.__name__))
            return func

        return decorator


def _load_v2_plugin(monkeypatch, tmp_path):
    events = _DummyEventManager()

    class _PluginBase:
        def __init__(self):
            self._store = {}
            self._data_path = tmp_path / "plugin_data"

        def get_data(self, key):
            return deepcopy(self._store.get(key))

        def save_data(self, key, value):
            self._store[key] = deepcopy(value)

        def get_data_path(self):
            return self._data_path

    sub_state = {"next_id": 100, "active": {}, "history": [], "enqueued": [], "deleted": []}

    class _SubscribeChain:
        def __init__(self):
            self.subscription_repository = SimpleNamespace(get=lambda sid: sub_state["active"].get(sid))
            self.subscription_search_repository = SimpleNamespace(
                enqueue=lambda **kw: (
                    sub_state["enqueued"].append(kw),
                    SimpleNamespace(
                        created_count=len(kw["subscription_ids"]),
                        coalesced_count=0,
                        batch=SimpleNamespace(batch_id="batch-v2"),
                    ),
                )[1]
            )

        def add(self, **kw):
            sid = sub_state["next_id"]
            sub_state["next_id"] += 1
            sub_state["active"][sid] = SimpleNamespace(
                id=sid,
                name=kw["title"],
                media_source=kw["media_source"],
                media_id=kw["media_id"],
                music_type=kw.get("music_type"),
                best_version=kw.get("best_version", 0),
                sites=kw.get("sites"),
                custom_words=kw.get("custom_words"),
                state="R",
                last_search=None,
            )
            return sid, ""

        def delete(self, sid):
            sub_state["deleted"].append(sid)
            sub_state["active"].pop(sid, None)

        def resume_search_queue(self, **_kw):
            return None

    class _MediaType:
        MUSIC = SimpleNamespace(value="音乐")

    class _EventType:
        TransferComplete = "transfer.complete"

    app_pkg = ModuleType("app")
    app_chain = ModuleType("app.chain")
    app_chain_sub = ModuleType("app.chain.subscribe")
    app_chain_sub.SubscribeChain = _SubscribeChain

    app_schemas = ModuleType("app.schemas")
    app_schemas_types = ModuleType("app.schemas.types")
    app_schemas_types.EventType = _EventType
    app_schemas_types.MediaSource = str
    app_schemas_types.MediaType = _MediaType

    app_sdk = ModuleType("app.sdk")
    app_sdk_events = ModuleType("app.sdk.events")
    app_sdk_events.eventmanager = events
    app_sdk_logging = ModuleType("app.sdk.logging")
    app_sdk_logging.logger = SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None, error=lambda *a, **k: None)
    app_sdk_media = ModuleType("app.sdk.media")
    app_sdk_media.MusicInfo = lambda **kw: SimpleNamespace(type="音乐", **kw)
    app_sdk_net = ModuleType("app.sdk.network")
    app_sdk_net.RequestUtils = lambda **_kw: SimpleNamespace(get_res=lambda *a, **k: None, post_res=lambda *a, **k: None)
    app_sdk_net.SecurityUtils = SimpleNamespace(sign_url=lambda u: u)
    app_sdk_plugin = ModuleType("app.sdk.plugin")
    app_sdk_plugin._PluginBase = _PluginBase
    app_sdk_queries = ModuleType("app.sdk.queries")
    app_sdk_queries.list_subscriptions = lambda *_a, **_k: SimpleNamespace(items=list(sub_state["active"].values()), has_next=False)
    app_sdk_queries.list_subscription_history = lambda *_a, **_k: SimpleNamespace(items=list(sub_state["history"]), has_next=False)
    app_sdk_sched = ModuleType("app.sdk.scheduler")
    app_sdk_sched.add_plugin_once_job = lambda *_a, **_k: True
    app_sdk_services = ModuleType("app.sdk.services")
    app_sdk_services.DownloaderHelper = lambda: SimpleNamespace(get_configs=lambda: {})

    app_app = ModuleType("app.application")
    app_app_cfg = ModuleType("app.application.configuration")
    app_app_cfg.get_configured_system_config = lambda: SimpleNamespace(get=lambda _k: {})
    app_app_dir = ModuleType("app.application.directory")
    app_app_dir.DirectoryHelper = lambda: SimpleNamespace(get_dir=lambda *_a, **_k: None)

    mutagen_mod = ModuleType("mutagen")
    mutagen_mod.File = lambda *_a, **_k: None
    mutagen_mod.MutagenError = Exception

    for name, mod in {
        "app": app_pkg,
        "app.chain": app_chain,
        "app.chain.subscribe": app_chain_sub,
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
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)

    pkg_name = "app.plugins.fnmusicplaylistsync"
    app_plugins = ModuleType("app.plugins")
    monkeypatch.setitem(sys.modules, "app.plugins", app_plugins)
    for mod_name in list(sys.modules):
        if mod_name == pkg_name or mod_name.startswith(pkg_name + "."):
            monkeypatch.delitem(sys.modules, mod_name, raising=False)

    spec = importlib.util.spec_from_file_location(pkg_name, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, pkg_name, module)
    spec.loader.exec_module(module)
    return module, sub_state, events


class _FakeFnClient:
    def __init__(self, all_tracks):
        self.all_tracks = list(all_tracks)
        self.playlists = [{"guid": "pl-fn", "name": "FN"}]
        self.playlist_tracks = []
        self.added = []
        self.scan_calls = 0

    def scan_all(self, force=True):
        self.scan_calls += 1
        return True

    def list_playlists(self):
        return list(self.playlists)

    def create_playlist(self, name):
        pl = {"guid": "pl-fn", "name": name}
        self.playlists.append(pl)
        return pl

    def list_playlist_tracks(self, _guid):
        return list(self.playlist_tracks)

    def list_all_tracks(self):
        return list(self.all_tracks)

    def add_tracks_to_playlist(self, guid, track_guids):
        self.added.append((guid, list(track_guids)))
        for g in track_guids:
            self.playlist_tracks.append({"guid": g})
        return True


def test_v2_metadata_zero_monkeypatch_and_legacy_give_up_days_migration(monkeypatch, tmp_path):
    module, _, events = _load_v2_plugin(monkeypatch, tmp_path)
    assert module.FnMusicPlaylistSync.plugin_version == "2.1.1"
    assert events.registered == [("transfer.complete", "on_transfer_complete")]

    plugin = module.FnMusicPlaylistSync()
    plugin.init_plugin({"enabled": True, "playlist_urls": "123", "give_up_days": 2})
    assert plugin._config["give_up_hours"] == 48
    sources = plugin.get_media_source()
    assert {s["media_source"] for s in sources} == {"qqmusic", "netease"}
    assert set(plugin.get_module().keys()) == {"recognize_media", "async_recognize_media", "recognize_music", "async_recognize_music"}
    plugin.stop_service()


def test_v2_end_to_end_direct_feiniu_reconcile_native_album_sub_and_fault_isolation(monkeypatch, tmp_path):
    module, sub_state, _ = _load_v2_plugin(monkeypatch, tmp_path)
    plugin = module.FnMusicPlaylistSync()
    plugin.init_plugin({
        "enabled": True,
        "dry_run": False,
        "playlist_urls": "9806963872",
        "max_active_subscriptions": 2,
        "batch_limit": 2,
        "subscribe_sites": [2, 6, 13],
        "give_up_hours": 12,
        "immediate_search": True,
        "fnmusic_enabled": True,
        "fnmusic_host": "http://172.100.0.1:5666",
        "fnmusic_username": "alice",
        "fnmusic_password": "secret",
        "fnmusic_playlist_name": "FN",
    })

    # Feiniu already has Jay Chou's 一路向北 (Traditional + bilingual tag!) and Rolling Stone 500's Back in Black
    fake_fn = _FakeFnClient([
        {"guid": "fn-jay-1", "title": "一路向北", "artists": [{"name": "周杰倫 (Jay Chou)"}],
         "audioSpec": {"path": "/vol2/音乐/周杰伦/11月的萧邦/12 - 一路向北.flac"}},
        {"guid": "fn-acdc-1", "title": "Back in Black", "artists": [{"name": "AC/DC"}],
         "audioSpec": {"path": "/vol2/音乐/AC-DC/Back in Black/06 - Back in Black.m4a"}},
    ])
    plugin._create_fnmusic_client = lambda: fake_fn

    songs = [
        {"mid": "q_jay1", "id": 1, "source": "qqmusic", "source_id": "q_jay1", "title": "一路向北", "artists": ["周杰伦"], "album": "十一月的萧邦", "album_mid": "alb_chopin", "year": 2005, "duration": 295},
        {"mid": "q_acdc", "id": 2, "source": "qqmusic", "source_id": "q_acdc", "title": "Back In Black", "artists": ["AC/DC"], "album": "Back In Black", "album_mid": "alb_bib", "year": 1980, "duration": 255},
        {"mid": "q_lb1", "id": 3, "source": "qqmusic", "source_id": "q_lb1", "title": "融化", "artists": ["梁博"], "album": "迷藏", "album_mid": "alb_mz", "year": 2015, "duration": 240},
        {"mid": "q_lb2", "id": 4, "source": "qqmusic", "source_id": "q_lb2", "title": "日落大道", "artists": ["梁博"], "album": "迷藏", "album_mid": "alb_mz", "year": 2015, "duration": 280},
        {"mid": "q_solo", "id": 5, "source": "qqmusic", "source_id": "q_solo", "title": "知我", "artists": ["国风堂"], "album": "知我", "album_mid": "alb_zw", "year": 2021, "duration": 210},
    ]
    plugin._fetch_playlists = lambda pids: ({"9806963872": {"id": "9806963872", "title": "FN", "total": len(songs), "songs": songs}}, {})

    # Sync 1: Feiniu directly discovers 一路向北 & Back In Black (no local mutagen scan needed!),
    # adds both to FN, and creates native ALBUM subscriptions ONLY for missing albums (迷藏 & 知我)!
    res1 = plugin.sync()
    assert res1["success"] is True
    assert res1["library"] == 2
    assert res1["fnmusic_synced"] == 2
    assert res1["created"] == 2  # 2 albums (迷藏 covers 2 songs, 知我 covers 1 song)
    assert len(sub_state["active"]) == 2
    assert all(s.music_type == "album" and s.best_version == 0 and s.sites == [2, 6, 13] for s in sub_state["active"].values())
    assert len(sub_state["enqueued"]) == 1

    # Verify recognize_media resolves native Album metadata cleanly
    mz_sub = next(s for s in sub_state["active"].values() if s.name == "迷藏")
    media = plugin.recognize_media(media_source=mz_sub.media_source, media_id=mz_sub.media_id, music_type="album")
    assert media is not None and media.music_type == "album" and media.album == "迷藏" and media.album_artist == "梁博" and media.total_tracks == 2

    # Sync 2: Upstream QQ playlist fetch COMPLETELY FAILS, while Feiniu now indexes 融化 & 日落大道!
    # Fault-isolated sync MUST still reconcile Feiniu Music, add both to FN, AND auto-complete 迷藏 album subscription!
    plugin._fetch_playlists = lambda pids: ({}, {"9806963872": "QQ 歌单暂时无法读取"})
    fake_fn.all_tracks.extend([
        {"guid": "fn-lb-1", "title": "融化", "artists": [{"name": "梁博"}], "audioSpec": {"path": "/vol2/音乐/梁博/迷藏/01 - 融化.flac"}},
        {"guid": "fn-lb-2", "title": "日落大道", "artists": [{"name": "梁博"}], "audioSpec": {"path": "/vol2/音乐/梁博/迷藏/02 - 日落大道.flac"}},
    ])
    res2 = plugin.sync()
    assert res2["success"] is True
    assert res2["partial_success"] is True
    assert res2["library"] == 4
    assert res2["fnmusic_synced"] == 4
    assert res2["completed"] == 1
    assert mz_sub.id in sub_state["deleted"]
    plugin.stop_service()


def test_v2_on_transfer_complete_schedules_backoff_rechecks_and_cleans_legacy_recordings(monkeypatch, tmp_path):
    module, sub_state, _ = _load_v2_plugin(monkeypatch, tmp_path)
    plugin = module.FnMusicPlaylistSync()
    plugin.init_plugin({
        "enabled": True,
        "playlist_urls": "9806963872",
        "fnmusic_enabled": True,
        "fnmusic_host": "http://172.100.0.1:5666",
        "fnmusic_username": "alice",
        "fnmusic_password": "secret",
    })
    plugin._fnmusic_debounce_seconds = 0.01
    plugin._fnmusic_recheck_delays = (0.01, 0.01)

    calls = []

    def fake_sync_fn(*, blocking_lock=False, auto_scan=None):
        calls.append(auto_scan)
        # First pass triggers scan and finds 0 added; second pass finds the newly scanned track!
        if len(calls) == 1:
            return {"success": True, "scan_triggered": True, "added": 0, "unmatched": 0}
        return {"success": True, "scan_triggered": False, "added": 1, "unmatched": 0}

    plugin.sync_fnmusic = fake_sync_fn
    evt = SimpleNamespace(event_data={"type": "音乐", "transferinfo": {"success": True}})
    plugin.on_transfer_complete(evt)
    time.sleep(0.15)
    assert calls == [True, False]

    # Verify cleanup_legacy_recordings deletes only v1 recording subs and leaves album subs intact
    sub_state["active"][1] = SimpleNamespace(id=1, media_source="qqmusic", media_id="old1", music_type="recording")
    sub_state["active"][2] = SimpleNamespace(id=2, media_source="netease", media_id="old2", music_type="recording")
    sub_state["active"][3] = SimpleNamespace(id=3, media_source="qqmusic", media_id="album:keep", music_type="album")
    sub_state["active"][4] = SimpleNamespace(id=4, media_source="musicbrainz", media_id="mb-1", music_type="recording")
    cleaned = plugin.cleanup_legacy_recordings()
    assert cleaned == {"success": True, "removed": 2, "failed": 0}
    assert set(sub_state["active"].keys()) == {3, 4}
    plugin.stop_service()


def test_v21_non_blocking_pipeline_strips_deluxe_and_advances_queue_immediately(monkeypatch, tmp_path):
    module, sub_state, _ = _load_v2_plugin(monkeypatch, tmp_path)
    plugin = module.FnMusicPlaylistSync()
    plugin.init_plugin({
        "enabled": True,
        "dry_run": False,
        "playlist_urls": "9806963872",
        "max_active_subscriptions": 1,
        "batch_limit": 1,
        "give_up_hours": 2,
        "not_found_cooldown_days": 7,
        "immediate_search": True,
        "fnmusic_enabled": False,
    })

    songs = [
        {"mid": "q_ed1", "id": 1, "source": "qqmusic", "source_id": "q_ed1", "title": "Shape of You", "artists": ["Ed Sheeran"], "album": "÷ (Deluxe)", "album_mid": "alb_div", "year": 2017, "duration": 233},
        {"mid": "q_ed2", "id": 2, "source": "qqmusic", "source_id": "q_ed2", "title": "Perfect", "artists": ["Ed Sheeran"], "album": "÷ (Deluxe)", "album_mid": "alb_div", "year": 2017, "duration": 263},
        {"mid": "q_lb1", "id": 3, "source": "qqmusic", "source_id": "q_lb1", "title": "融化", "artists": ["梁博"], "album": "迷藏", "album_mid": "alb_mz", "year": 2015, "duration": 240},
    ]
    plugin._fetch_playlists = lambda pids: ({"9806963872": {"id": "9806963872", "title": "FN", "total": len(songs), "songs": songs}}, {})
    plugin._library_index = lambda settings=None: {}

    # Sync 1: Creates 1 subscription for ÷ (Deluxe), stripped to "÷" with year=None!
    res1 = plugin.sync()
    assert res1["created"] == 1
    first_sub = next(iter(sub_state["active"].values()))
    assert first_sub.name == "÷"
    assert first_sub.custom_words and "@global" in first_sub.custom_words and "=>" in first_sub.custom_words
    media = plugin.recognize_media(media_source=first_sub.media_source, media_id=first_sub.media_id, music_type="album")
    assert media.title == "÷"
    assert media.album == "÷"
    assert media.year is None

    # Simulate MP finishing search for first_sub with 0 hits (state="R", task_state="completed").
    plugin._latest_search_task_states = lambda sids: {first_sub.id: "completed"}

    # Sync 2 (moments later, well under give_up_hours=2): MUST immediately retire ÷ (Deluxe)
    # and advance the queue to create the subscription for 迷藏 with ZERO blocking!
    res2 = plugin.sync()
    assert res2["retired"] == 1
    assert first_sub.id in sub_state["deleted"]
    assert res2["created"] == 1
    second_sub = next(iter(sub_state["active"].values()))
    assert second_sub.name == "迷藏"
    plugin.stop_service()
