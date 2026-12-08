"""飞牛音乐歌单同步 v2.0.0：
1. 期望清单层（QQ/网易云歌单快照，带版权下架保护，上游超时绝不阻断下游）；
2. 飞牛曲库直连对账层（直接比对期望歌单与飞牛全量曲库，简繁/双语匹配，只增不删同步进 FN 歌单，入库自动退避复核）；
3. 原生专辑聚合订阅层（缺失曲目按专辑聚合，零 monkey-patch，100% 走 MoviePilot 原生整专搜索/下载/硬链刮削）。
"""

import fcntl
import hashlib
import json
import os
import threading
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from mutagen import File as AudioFile, MutagenError

from app.chain.subscribe import SubscribeChain
from app.schemas.types import EventType, MediaSource, MediaType
from app.sdk.events import eventmanager
from app.sdk.logging import logger
from app.sdk.media import MusicInfo
from app.sdk.network import RequestUtils, SecurityUtils
from app.sdk.plugin import _PluginBase
from app.sdk.queries import list_subscription_history, list_subscriptions
from app.sdk.scheduler import add_plugin_once_job

from .core import (
    AUDIO_EXTENSIONS,
    MUSIC_CUSTOM_WORDS,
    MUSIC_SOURCES,
    PlaylistError,
    aggregate_albums,
    artist_keys,
    clean_album_title,
    fetch_netease_playlist,
    fetch_playlist,
    media_key,
    merge_playlists,
    netease_playlist_id,
    playlist_id,
    playlist_ids,
    process_pending_albums,
    summary,
    text_key,
    to_simplified,
    track_key,
)
from .fnmusic import FnMusicClient, redact_secrets, sync_fnmusic_playlist
from .lifecycle import song_lifecycle
from .page import page_projection
from .retirement import compute_subscribe_budget, reopen_not_found_albums, retire_unfound_albums


def _non_negative_int(value, default, *, maximum=None):
    if isinstance(value, bool):
        return default
    if value is None or str(value).strip() == "":
        result = default
    else:
        try:
            result = int(value)
        except (TypeError, ValueError):
            result = default
    result = max(0, result)
    if maximum is not None:
        result = min(maximum, result)
    return result


def _parse_subscribe_sites(value):
    if not value or isinstance(value, bool):
        return []
    if isinstance(value, str):
        cleaned = value.strip().strip("[]")
        for sep in ("，", ";", "；", "\n", "\r", "\t"):
            cleaned = cleaned.replace(sep, ",")
        items = [part for chunk in cleaned.split(",") for part in chunk.split()]
    elif isinstance(value, (list, tuple, set)):
        items = value
    else:
        items = [value]
    sites = []
    for item in items:
        if item is None or isinstance(item, bool):
            continue
        try:
            site_id = int(str(item).strip())
        except (TypeError, ValueError):
            continue
        if site_id > 0 and site_id not in sites:
            sites.append(site_id)
    return sites


def _event_field(obj, key, default=None):
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


class FnMusicPlaylistSync(_PluginBase):
    """QQ/网易云歌单 → 飞牛曲库直连对账 + MoviePilot 原生整专聚合订阅。"""

    plugin_name = "飞牛音乐歌单同步"
    plugin_desc = "持续同步 QQ 与网易云歌单：飞牛曲库直连对账只增不删进 FN 歌单，缺失歌曲按专辑聚合走 MoviePilot 原生整专订阅（非阻塞队列）。"
    plugin_icon = "https://raw.githubusercontent.com/Aiden-Z/MoviePilot-Plugins/main/icons/MusicPlaylistSync-1.7.1.png"
    plugin_version = "2.1.1"
    plugin_author = "Aiden-Z"
    author_url = "https://github.com/Aiden-Z/MoviePilot-Plugins"
    plugin_config_prefix = "fnmusicplaylistsync_"
    plugin_order = 70
    auth_level = 1

    SOURCE = "qqmusic"
    STATE_KEY = "sync_state_v1"
    AUDIO_EXTENSIONS = AUDIO_EXTENSIONS
    FNMUSIC_DEBOUNCE_SECONDS = 30.0
    FNMUSIC_RECHECK_DELAYS = (60.0, 180.0)

    def init_plugin(self, config=None):
        """初始化配置与持久化账本；零 monkey-patch，不修改宿主任何内部方法。"""
        if hasattr(self, "_stop"):
            self._stop.set()
        prior_timer = getattr(self, "_fnmusic_timer", None)
        if prior_timer is not None:
            prior_timer.cancel()
        self._stop = threading.Event()
        raw = config or {}

        # Migrate legacy give_up_days -> give_up_hours seamlessly when give_up_hours is not yet set.
        if raw.get("give_up_hours") is not None and str(raw.get("give_up_hours")).strip() != "":
            give_up_hours = _non_negative_int(raw.get("give_up_hours"), 2, maximum=8760)
        elif raw.get("give_up_days") is not None and str(raw.get("give_up_days")).strip() != "":
            give_up_hours = _non_negative_int(raw.get("give_up_days"), 1, maximum=365) * 24
        else:
            give_up_hours = 2

        self._config = {
            "enabled": False,
            "playlist_urls": "",
            "netease_playlist_urls": "",
            "interval": 15,
            "subscribe_workers": 4,
            "immediate_search": True,
            "save_path": "",
            "library_path": "",
            "downloader": "",
            "dry_run": True,
            "max_active_subscriptions": 8,
            "batch_limit": 8,
            "subscribe_sites": [],
            "give_up_hours": give_up_hours,
            "not_found_cooldown_days": 7,
            "fnmusic_enabled": False,
            "fnmusic_host": "",
            "fnmusic_username": "",
            "fnmusic_password": "",
            "fnmusic_playlist_name": "FN",
            "fnmusic_auto_scan": True,
            "fnmusic_remove_missing": False,
        }
        self._config.update(raw)
        self._config["give_up_hours"] = give_up_hours
        self._config["interval"] = max(1, int(self._config.get("interval") or 15))
        self._config["subscribe_workers"] = max(1, min(8, int(self._config.get("subscribe_workers") or 4)))
        self._config["max_active_subscriptions"] = _non_negative_int(
            self._config.get("max_active_subscriptions"), 8, maximum=1000
        )
        self._config["batch_limit"] = _non_negative_int(
            self._config.get("batch_limit"), 8, maximum=1000
        )
        self._config["subscribe_sites"] = _parse_subscribe_sites(self._config.get("subscribe_sites"))
        self._config["not_found_cooldown_days"] = _non_negative_int(
            self._config.get("not_found_cooldown_days"), 7, maximum=3650
        )
        self._config["fnmusic_enabled"] = bool(self._config.get("fnmusic_enabled"))
        self._config["fnmusic_host"] = str(self._config.get("fnmusic_host") or "").strip()
        self._config["fnmusic_username"] = str(self._config.get("fnmusic_username") or "").strip()
        self._config["fnmusic_password"] = str(self._config.get("fnmusic_password") or "")
        self._config["fnmusic_playlist_name"] = str(self._config.get("fnmusic_playlist_name") or "FN").strip() or "FN"
        self._config["fnmusic_auto_scan"] = bool(self._config.get("fnmusic_auto_scan", True))
        self._config["fnmusic_remove_missing"] = False

        self._fnmusic_client = None
        self._fnmusic_client_key = None
        self._fnmusic_timer_lock = threading.Lock()
        self._fnmusic_timer = None
        self._fnmusic_debounce_seconds = self.FNMUSIC_DEBOUNCE_SECONDS
        self._fnmusic_recheck_delays = self.FNMUSIC_RECHECK_DELAYS

        self._state = self.get_data(self.STATE_KEY) or {"version": 3, "tracks": {}, "albums": {}}
        if not isinstance(self._state.get("albums"), dict):
            self._state["albums"] = {}
        if self._state.get("tracks"):
            aggregate_albums(self._state, time.time())

        if self._config.get("enabled") and not self._has_playlists():
            logger.warning("飞牛音乐歌单同步已启用，但未填写任何 QQ 或网易云歌单链接或 ID")

    def _has_playlists(self):
        return bool(
            str(self._config.get("playlist_urls") or "").strip()
            or str(self._config.get("netease_playlist_urls") or "").strip()
        )

    def get_state(self):
        return bool(self._config.get("enabled") and self._has_playlists())

    def get_service(self):
        if not self.get_state():
            return []
        return [{
            "id": self.__class__.__name__,
            "name": "音乐歌单同步",
            "trigger": "interval",
            "func": self.sync,
            "kwargs": {"minutes": self._config["interval"]},
        }]

    def get_media_source(self):
        """向宿主声明 QQ 与网易云音乐来源。"""
        return [
            {"name": title, "media_source": source, "media_types": [MediaType.MUSIC.value]}
            for source, title in ((self.SOURCE, "QQ音乐歌单"), ("netease", "网易云音乐歌单"))
        ]

    def get_module(self):
        """提供宿主媒体识别与音乐识别模块入口。"""
        return {
            "recognize_media": self.recognize_media,
            "async_recognize_media": self.async_recognize_media,
            "recognize_music": self.recognize_music,
            "async_recognize_music": self.async_recognize_music,
        }

    async def async_recognize_media(self, **kwargs):
        return self.recognize_media(**kwargs)

    def recognize_music(self, media_source, media_id, music_type=None, **kwargs):
        return self.recognize_media(media_source=media_source, media_id=media_id, music_type=music_type)

    async def async_recognize_music(self, media_source, media_id, music_type=None, **kwargs):
        return self.recognize_music(media_source, media_id, music_type)

    def recognize_media(self, meta=None, mtype=None, media_source=None, media_id=None, music_type=None, **kwargs):
        """原生提供 QQ/网易云专辑元数据（兼容历史单曲记录查询）。"""
        source = str(media_source or "")
        if mtype not in (None, MediaType.MUSIC) or source not in MUSIC_SOURCES or not media_id:
            return None
        state = self.get_data(self.STATE_KEY) or self._state
        sid_str = str(media_id)

        # Primary v2 path: native Album recognition
        if music_type == "album" or sid_str.startswith("album:"):
            albums = state.get("albums") or {}
            album = next(
                (
                    alb for alb in albums.values()
                    if str(alb.get("media_source") or "") == source and str(alb.get("media_id") or "") == sid_str
                ),
                None,
            )
            if not album:
                return None
            raw_aid = sid_str.split(":", 1)[1] if ":" in sid_str else sid_str
            cover = album.get("cover_url") or (
                f"https://y.gtimg.cn/music/photo_new/T002R500x500M000{raw_aid}.jpg"
                if source == "qqmusic" and raw_aid.isalnum()
                else None
            )
            detail_link = (
                f"https://music.163.com/album?id={raw_aid}"
                if source == "netease" and raw_aid.isdigit()
                else (f"https://y.qq.com/n/ryqq_v2/albumDetail/{raw_aid}" if source == "qqmusic" and raw_aid.isalnum() else None)
            )
            artists = list(album.get("artists") or ([album["artist"]] if album.get("artist") else []))
            total_tracks = max(
                1,
                int(album.get("total_tracks") or len(album.get("track_mids") or []) or 1),
            )
            clean_title = clean_album_title(album["album"])
            simplified_title = to_simplified(clean_title)
            title_aliases = [clean_title]
            if simplified_title and simplified_title != clean_title:
                title_aliases.append(simplified_title)
            return MusicInfo(
                media_source=MediaSource(source),
                media_id=sid_str,
                music_type="album",
                title=clean_title,
                album=clean_title,
                artists=artists,
                album_artist=album.get("artist") or (artists[0] if artists else None),
                year=None,
                total_tracks=total_tracks,
                cover_url=cover,
                title_aliases=title_aliases,
                artist_aliases=artists,
                detail_link=detail_link,
            )

        # Backward-compatible fallback for historical recording entries
        tracks = state.get("tracks") or {}
        item = tracks.get(track_key(state, source, sid_str))
        if not item:
            return None
        song = item["song"]
        album_mid = song.get("album_mid", "")
        cover = song.get("cover_url") if source == "netease" else (
            f"https://y.gtimg.cn/music/photo_new/T002R500x500M000{album_mid}.jpg" if album_mid.isalnum() else None
        )
        artists = list(song.get("artists") or [])
        return MusicInfo(
            media_source=MediaSource(source),
            media_id=sid_str,
            music_type="recording",
            title=song["title"],
            artists=artists,
            album=song.get("album") or None,
            album_artist=artists[0] if artists else None,
            year=song.get("year"),
            release_date=song.get("release_date") or None,
            duration=song.get("duration") or None,
            track_number=song.get("track_number") or None,
            cover_url=cover,
            title_aliases=[song["title"]],
            artist_aliases=artists,
            detail_link=(
                f"https://music.163.com/song?id={sid_str}"
                if source == "netease"
                else f"https://y.qq.com/n/ryqq_v2/songDetail/{sid_str}"
            ),
        )

    def stop_service(self):
        if hasattr(self, "_stop"):
            self._stop.set()
        lock = getattr(self, "_fnmusic_timer_lock", None)
        if lock is not None:
            with lock:
                timer = getattr(self, "_fnmusic_timer", None)
                if timer is not None:
                    timer.cancel()
                    self._fnmusic_timer = None

    # ── Settings & Host Queries ─────────────────────────────────────────────

    def _download_options(self):
        return {
            "downloader": str(self._config.get("downloader") or "").strip() or None,
            "save_path": str(self._config.get("save_path") or "").strip() or None,
        }

    def _resolved_settings(self):
        from app.application.configuration import get_configured_system_config
        from app.application.directory import DirectoryHelper
        from app.sdk.services import DownloaderHelper

        options = self._download_options()
        configs = DownloaderHelper().get_configs()
        default_dl = next((name for name, item in configs.items() if item.enabled and item.default), None)
        sub_cfg = get_configured_system_config().get("SubscribeMusicConfig") or {}
        mp_downloader = sub_cfg.get("downloader") or default_dl
        music_dir = DirectoryHelper().get_dir(MediaType.MUSIC)
        mp_save = music_dir.download_path if music_dir else None
        mp_library = music_dir.library_path if music_dir else None
        return {
            "downloader": options["downloader"] or mp_downloader,
            "save_path": options["save_path"] or mp_save,
            "library_path": str(self._config.get("library_path") or "").strip() or mp_library,
            "library_storage": "local" if str(self._config.get("library_path") or "").strip() else (music_dir.library_storage if music_dir else "local"),
            "transfer_type": music_dir.transfer_type if music_dir else None,
            "follow_mp": {
                "downloader": not options["downloader"],
                "save_path": not options["save_path"],
                "library_path": not str(self._config.get("library_path") or "").strip(),
            },
            "error": "",
        }

    # ── Upstream QQ & NetEase Fetchers ──────────────────────────────────────

    def _resolve_playlist_id(self, value: str) -> str:
        try:
            return playlist_id(value)
        except PlaylistError:
            url = urlsplit(str(value or "").strip())
            if url.scheme not in ("http", "https") or not (
                url.hostname == "qq.com" or (url.hostname or "").endswith(".qq.com")
            ):
                raise
            current = url.geturl()
            for _ in range(5):
                if self._stop.is_set():
                    raise PlaylistError("插件已停止，未解析短链")
                response = RequestUtils(timeout=15, headers={"User-Agent": "Mozilla/5.0"}).get_res(
                    current, allow_redirects=False
                )
                location = response.headers.get("Location") if response is not None else None
                if not location:
                    break
                current = urljoin(current, location)
                target = urlsplit(current)
                if target.scheme not in ("http", "https") or not (
                    target.hostname == "qq.com" or (target.hostname or "").endswith(".qq.com")
                ):
                    raise PlaylistError("QQ 短链跳转目标不在 qq.com 域名下")
                try:
                    return playlist_id(current)
                except PlaylistError:
                    continue
            raise PlaylistError("无法从 QQ 分享短链中解析歌单 ID，请粘贴完整歌单链接或数字 ID")

    def _netease_request(self, route, query):
        if self._stop.is_set():
            raise PlaylistError("插件已停止，本次不更新网易云快照")
        if route == "/playlist/detail":
            path, data = "/api/v6/playlist/detail", {"id": str(query["id"]), "n": 100000, "s": 0}
        elif route == "/song/detail":
            ids = [int(sid) for sid in query["ids"].split(",")]
            path, data = "/api/v3/song/detail", {"c": json.dumps([{"id": sid} for sid in ids]), "ids": json.dumps(ids)}
        else:
            raise PlaylistError("不支持的网易云元数据请求")
        response = RequestUtils(
            timeout=25,
            headers={"Referer": "https://music.163.com/", "User-Agent": "Mozilla/5.0"},
        ).post_res("https://music.163.com" + path, data=data, allow_redirects=False)
        if response is None or response.status_code != 200:
            raise PlaylistError("网易云歌单暂时无法读取，下个周期自动重试")
        try:
            return response.json()
        except ValueError as error:
            raise PlaylistError("网易云返回了无效的元数据响应") from error

    def _qq_request(self, module, method, param):
        if self._stop.is_set():
            raise PlaylistError("插件已停止，本次不更新歌单快照")
        body = {
            "comm": {"ct": 24, "cv": 0},
            "req_0": {"module": module, "method": method, "param": param},
        }
        response = RequestUtils(
            timeout=25,
            headers={
                "Referer": "https://y.qq.com/",
                "User-Agent": "Mozilla/5.0",
                "Content-Type": "application/json",
            },
        ).post_res("https://u.y.qq.com/cgi-bin/musicu.fcg", json=body)
        if response is None or response.status_code != 200:
            raise PlaylistError("QQ 歌单暂时无法读取，下个周期自动重试")
        return response.json()

    def _fetch_filtered(self, items):
        tracks = []
        for start in range(0, len(items), 50):
            batch = items[start:start + 50]
            try:
                response = self._qq_request(
                    "music.trackInfo.UniformRuleCtrl",
                    "CgiGetTrackInfo",
                    {
                        "ids": [int(x["songid"]) for x in batch],
                        "types": [int(x.get("songtype") or 0) for x in batch],
                        "ctx": 0,
                        "client": 1,
                        "modify_stamp": [0] * len(batch),
                    },
                )
                result = response.get("req_0") or {}
                if response.get("code") == 0 and result.get("code") == 0:
                    tracks.extend((result.get("data") or {}).get("tracks") or [])
            except (PlaylistError, ValueError, KeyError):
                continue
        return tracks

    def _fetch_playlists(self, pids):
        snapshots, errors = {}, {}

        def fetch_one(pid):
            if pid.startswith("netease:"):
                return fetch_netease_playlist(self._netease_request, pid.split(":", 1)[1])
            return fetch_playlist(
                lambda id_, offset, limit: self._qq_request(
                    "music.srfDissInfo.aiDissInfo",
                    "uniform_get_Dissinfo",
                    {
                        "disstid": int(id_),
                        "userinfo": 1,
                        "tag": 1,
                        "song_begin": offset,
                        "song_num": limit,
                        "orderlist": 1,
                    },
                ),
                pid,
                fetch_filtered=self._fetch_filtered,
            )

        with ThreadPoolExecutor(max_workers=min(4, len(pids)), thread_name_prefix="fnm-fetch") as executor:
            futures = {executor.submit(fetch_one, pid): pid for pid in pids}
            for future in as_completed(futures):
                pid = futures[future]
                try:
                    snapshots[pid] = future.result()
                except Exception as error:
                    errors[pid] = str(error)[:250] if isinstance(error, PlaylistError) else "歌单暂时无法读取，下个周期自动重试"
                    logger.warning(f"音乐歌单 {pid} 读取失败：{errors[pid]}")
        return snapshots, errors

    # ── Local Library Fallback (with zhconv + artist_keys) ──────────────────

    def _library_index(self, settings=None):
        """仅在飞牛音乐未启用或暂不可达时作为兜底，使用简繁统一与双语歌手拆分匹配本地曲库。"""
        wanted = {
            text_key(x["song"]["title"])
            for x in (self._state.get("tracks") or {}).values()
            if x.get("present") and x.get("status") != "library"
        }
        index = {}
        if not wanted:
            return index
        settings = settings or self._resolved_settings()
        if not settings.get("library_path") or settings.get("library_storage") not in (None, "local"):
            return index
        root = Path(settings["library_path"])
        if not root.is_dir():
            return index
        for folder, dirs, files in os.walk(root, followlinks=False):
            dirs[:] = [d for d in dirs if not d.startswith((".", "@", "#"))]
            if self._stop.is_set():
                break
            for name in files:
                path = Path(folder) / name
                if path.suffix.lower() not in self.AUDIO_EXTENSIONS or path.is_symlink():
                    continue
                try:
                    stat = path.stat()
                    if not stat.st_size:
                        continue
                    audio = AudioFile(path, easy=True)
                    if not audio or not audio.tags:
                        continue
                    title = text_key((audio.get("title") or [""])[0])
                    if title not in wanted:
                        continue
                    for akey in artist_keys(audio.get("artist") or []):
                        index[(title, akey)] = str(path)
                except (MutagenError, OSError, ValueError, KeyError):
                    continue
        return index

    def _mark_library_tracks(self, library):
        changed = False
        for item in (self._state.get("tracks") or {}).values():
            if not item.get("present") or item.get("status") == "library":
                continue
            song = item.get("song") or {}
            tkey = text_key(song.get("title") or "")
            if not tkey:
                continue
            hit = next(
                (library[(tkey, akey)] for akey in artist_keys(song.get("artists") or []) if (tkey, akey) in library),
                None,
            )
            if hit:
                item.update(status="library", library_path=hit, error="", subscription_id=None)
                changed = True
        return changed

    # ── Feiniu Music Direct Reconciliation & Backoff Recheck ────────────────

    def _fnmusic_secrets(self):
        pwd = str(self._config.get("fnmusic_password") or "")
        secrets = [pwd]
        if pwd:
            secrets.append(hashlib.sha256(pwd.encode("utf-8")).hexdigest())
        client = getattr(self, "_fnmusic_client", None)
        if client is not None:
            for val in (
                getattr(client, "password", None),
                getattr(client, "_password_hash", None),
                getattr(client, "_token", None),
            ):
                if val:
                    secrets.append(str(val))
            secrets.extend(getattr(client, "_known_tokens", []) or [])
        return [s for s in dict.fromkeys(secrets) if s]

    def _create_fnmusic_client(self):
        key = (
            str(self._config.get("fnmusic_host") or "").strip(),
            str(self._config.get("fnmusic_username") or "").strip(),
            str(self._config.get("fnmusic_password") or ""),
        )
        if getattr(self, "_fnmusic_client_key", None) != key or getattr(self, "_fnmusic_client", None) is None:
            self._fnmusic_client = FnMusicClient(key[0], key[1], key[2])
            self._fnmusic_client_key = key
        return self._fnmusic_client

    def _sync_fnmusic_state(self, *, now=None, auto_scan=None):
        if not self._config.get("fnmusic_enabled"):
            return {"success": False, "skipped": True, "added": 0, "removed": 0, "matched": 0, "discovered": 0, "unmatched": 0, "error": ""}
        now = float(now if now is not None else time.time())
        host = str(self._config.get("fnmusic_host") or "").strip()
        username = str(self._config.get("fnmusic_username") or "").strip()
        password = str(self._config.get("fnmusic_password") or "")
        if not host or not username or not password:
            msg = "请先填写飞牛音乐地址、用户名和密码"
            self._state.setdefault("fnmusic", {})["last_error"] = msg
            return {"success": False, "added": 0, "removed": 0, "matched": 0, "discovered": 0, "unmatched": 0, "error": msg}
        try:
            client = self._create_fnmusic_client()
            use_scan = bool(self._config.get("fnmusic_auto_scan", True)) if auto_scan is None else bool(auto_scan)
            result = sync_fnmusic_playlist(
                self._state,
                client,
                playlist_name=self._config.get("fnmusic_playlist_name") or "FN",
                auto_scan=use_scan,
                remove_missing=False,
                now=now,
                direct_reconcile=True,
            )
            if not result.get("success") and result.get("error"):
                logger.warning(f"飞牛音乐歌单同步失败：{result['error']}")
            elif result.get("added") or result.get("discovered"):
                logger.info(
                    f"飞牛音乐直连对账完成：发现曲库已有 {result.get('discovered', 0)} 首，向 {result['playlist_name']} 新增 {result['added']} 首，已同步 {summary(self._state)['fnmusic_synced']} 首"
                )
            return result
        except Exception as error:
            msg = redact_secrets(error, self._fnmusic_secrets())[:250]
            self._state.setdefault("fnmusic", {})["last_error"] = msg
            logger.warning(f"飞牛音乐歌单同步失败：{msg}")
            return {"success": False, "added": 0, "removed": 0, "matched": 0, "discovered": 0, "unmatched": 0, "error": msg}

    def sync_fnmusic(self, *, blocking_lock: bool = False, auto_scan=None):
        """直接拉取飞牛音乐全量曲库与歌单对账并只增不删加入目标歌单，不创建 PT 订阅。"""
        if self._stop.is_set():
            return {"success": False, "message": "插件已停止"}
        if not self._config.get("fnmusic_enabled"):
            return {"success": False, "message": "飞牛音乐歌单同步未启用"}
        directory = self.get_data_path()
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "sync.lock").open("a") as lock:
            flags = fcntl.LOCK_EX if blocking_lock else (fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                fcntl.flock(lock, flags)
            except BlockingIOError:
                return {"success": False, "message": "已有同步任务运行中"}
            if self._stop.is_set():
                return {"success": False, "message": "插件已停止"}
            self._state = self.get_data(self.STATE_KEY) or {"version": 3, "tracks": {}, "albums": {}}
            now = time.time()
            result = self._sync_fnmusic_state(now=now, auto_scan=auto_scan)
            if self._state.get("tracks"):
                aggregate_albums(self._state, now)
            self._save(self._state)
            return {**result, "fnmusic_synced": summary(self._state)["fnmusic_synced"]}

    def _is_music_transfer_event(self, event):
        data = getattr(event, "event_data", None)
        if not data:
            return False
        transferinfo = _event_field(data, "transferinfo")
        if transferinfo is not None and _event_field(transferinfo, "success", True) is False:
            return False
        media = _event_field(data, "mediainfo") or _event_field(data, "media_info")
        if media is not None and str(_event_field(media, "media_source", "") or "") in MUSIC_SOURCES:
            return True
        mtype = _event_field(data, "type") or _event_field(data, "mtype") or _event_field(media, "type", None)
        music_value = str(getattr(MediaType.MUSIC, "value", MediaType.MUSIC)).casefold()
        if mtype is not None:
            mtype_text = str(getattr(mtype, "value", mtype)).strip().casefold()
            return mtype == MediaType.MUSIC or mtype_text in (music_value, "music", "音乐")
        fileitem = _event_field(data, "fileitem") or _event_field(transferinfo, "target_item") or _event_field(transferinfo, "fileitem")
        path_value = _event_field(fileitem, "path") or ""
        return bool(path_value and Path(str(path_value)).suffix.lower() in self.AUDIO_EXTENSIONS)

    def _schedule_fnmusic_sync(self, *, delay=None, attempt=0):
        lock = getattr(self, "_fnmusic_timer_lock", None)
        if lock is None:
            return False
        with lock:
            if self._stop.is_set() or not self.get_state() or not self._config.get("fnmusic_enabled"):
                return False
            existing = getattr(self, "_fnmusic_timer", None)
            if existing is not None:
                existing.cancel()
            wait_sec = float(self._fnmusic_debounce_seconds if delay is None else delay)
            timer = threading.Timer(wait_sec, self._run_debounced_fnmusic_sync, kwargs={"attempt": attempt})
            timer.daemon = True
            self._fnmusic_timer = timer
            timer.start()
            return True

    def _run_debounced_fnmusic_sync(self, *, attempt=0):
        lock = getattr(self, "_fnmusic_timer_lock", None)
        if lock is not None:
            with lock:
                if getattr(self, "_fnmusic_timer", None) is threading.current_thread():
                    self._fnmusic_timer = None
        if self._stop.is_set() or not self.get_state() or not self._config.get("fnmusic_enabled"):
            return
        try:
            # First pass triggers Feiniu scan; backoff rechecks wait for async scan without re-triggering.
            res = self.sync_fnmusic(blocking_lock=True, auto_scan=(attempt == 0))
            recheck_delays = tuple(getattr(self, "_fnmusic_recheck_delays", self.FNMUSIC_RECHECK_DELAYS) or ())
            if (
                res.get("success")
                and not self._stop.is_set()
                and attempt < len(recheck_delays)
                and (res.get("scan_triggered") or res.get("unmatched", 0) > 0 or (attempt == 0 and res.get("added", 0) == 0))
            ):
                self._schedule_fnmusic_sync(delay=recheck_delays[attempt], attempt=attempt + 1)
        except Exception as error:
            logger.warning(f"音乐入库后防抖同步飞牛歌单失败：{redact_secrets(error, self._fnmusic_secrets())[:250]}")

    @eventmanager.register(EventType.TransferComplete)
    def on_transfer_complete(self, event):
        """监听音乐入库完成事件：防抖触发飞牛扫盘 + 退避复核，确保新曲自动入 FN 歌单。"""
        if not event or not self.get_state() or not self._config.get("fnmusic_enabled") or self._stop.is_set():
            return event
        if self._is_music_transfer_event(event):
            self._schedule_fnmusic_sync(attempt=0)
        return event

    # ── Native MoviePilot Album Subscription Management ─────────────────────

    def _save(self, state):
        self.save_data(self.STATE_KEY, state)

    def _existing_album_subscriptions(self):
        existing = {}
        filters = {"media_types": [MediaType.MUSIC]}
        for query in (list_subscriptions, list_subscription_history):
            page = 1
            while True:
                result = query(filters, {"page": page, "count": 200})
                for item in result.items:
                    if str(item.media_source or "") in MUSIC_SOURCES and getattr(item, "music_type", None) == "album":
                        existing[media_key(item.media_source, item.media_id)] = item.id
                if not result.has_next:
                    break
                page += 1
        return existing

    def _active_album_subscription_keys(self):
        active, page = set(), 1
        while True:
            result = list_subscriptions({"media_types": [MediaType.MUSIC]}, {"page": page, "count": 200})
            for item in result.items:
                if str(item.media_source or "") in MUSIC_SOURCES and getattr(item, "music_type", None) == "album":
                    active.add(media_key(item.media_source, item.media_id))
            if not result.has_next:
                return active
            page += 1

    def _subscribe_album(self, album: dict):
        """创建 MoviePilot 原生整专订阅（零 monkey-patch，剥离装帧后缀、不传严格年份，并附带音乐专用自定义识别词）。"""
        options = self._download_options()
        sites = self._config.get("subscribe_sites") or []
        return SubscribeChain().add(
            title=clean_album_title(album["album"]),
            year="",
            mtype=MediaType.MUSIC,
            media_source=MediaSource(album["media_source"]),
            media_id=album["media_id"],
            music_type="album",
            downloader=options["downloader"],
            save_path=options["save_path"],
            sites=list(sites) if sites else None,
            custom_words="\n".join(MUSIC_CUSTOM_WORDS),
            best_version=0,
            exist_ok=True,
            message=False,
            username="飞牛音乐歌单同步",
        )

    def _queue_album_search(self):
        """等同手动搜索：将新建的本插件专辑订阅直接推入 MoviePilot 原生搜索队列并立即唤醒。"""
        chain = SubscribeChain()
        targets, items = [], []
        for album in (self._state.get("albums") or {}).values():
            if not album.get("present") or album.get("status") != "subscribed":
                continue
            if not album.get("search_pending", not album.get("search_requested_at")):
                continue
            sid = album.get("subscription_id")
            native = chain.subscription_repository.get(sid) if sid else None
            if (
                native
                and str(native.media_source) in MUSIC_SOURCES
                and str(native.media_source) == str(album.get("media_source") or "")
                and str(native.media_id) == str(album.get("media_id") or "")
            ):
                targets.append(sid)
            items.append(album)
        queued = None
        if targets:
            queued = chain.subscription_search_repository.enqueue(
                subscription_ids=tuple(dict.fromkeys(targets)),
                source="manual",
                priority=100,
                available_at_by_subscription=None,
            )
        requested_at = time.time()
        for album in items:
            album.update(search_pending=False, search_requested_at=requested_at)
        if queued:
            self._state["last_search"] = {
                "requested_at": requested_at,
                "targets": len(targets),
                "created": queued.created_count,
                "coalesced": queued.coalesced_count,
                "batch_id": str(queued.batch.batch_id),
            }
        self._save(self._state)
        if targets:
            started = add_plugin_once_job(
                self.__class__.__name__,
                "immediate_search",
                chain.resume_search_queue,
                "飞牛音乐专辑立即搜索下载",
                delay_seconds=0,
                func_kwargs={"limit": max(50, len(targets))},
            )
            logger.info(f"专辑立即搜索：{len(targets)} 张专辑订阅已进入原生搜索队列，立即唤醒={started}")
        return len(targets)

    def _latest_search_task_states(self, subscription_ids):
        """只读查询每个专辑订阅最新一次 MP 搜索任务状态，用于对齐 MP 原生 N -> R 非阻塞退场。"""
        sids = [int(sid) for sid in subscription_ids if sid]
        if not sids:
            return {}
        try:
            from sqlalchemy import select
            from app.db.models.subscriptionsearch import SubscriptionSearchTask
            from app.db.uow import run_sync_transaction

            def _query(session):
                stmt = (
                    select(
                        SubscriptionSearchTask.subscription_id,
                        SubscriptionSearchTask.state,
                    )
                    .where(SubscriptionSearchTask.subscription_id.in_(sids))
                    .order_by(
                        SubscriptionSearchTask.updated_at.desc(),
                        SubscriptionSearchTask.id.desc(),
                    )
                )
                states = {}
                for sub_id, task_state in session.execute(stmt).all():
                    if sub_id not in states:
                        states[int(sub_id)] = str(task_state or "")
                return states

            return run_sync_transaction(_query)
        except Exception:
            return {}

    def _history_album_keys(self):
        keys, page = set(), 1
        while True:
            result = list_subscription_history({"media_types": [MediaType.MUSIC]}, {"page": page, "count": 200})
            for item in result.items:
                if str(item.media_source or "") in MUSIC_SOURCES and getattr(item, "music_type", None) == "album":
                    keys.add(media_key(item.media_source, item.media_id))
            if not result.has_next:
                return keys
            page += 1

    def maintain_subscriptions(self, *, now=None):
        now = float(now if now is not None else time.time())
        active_subs = {}
        page = 1
        while True:
            result = list_subscriptions({"media_types": [MediaType.MUSIC]}, {"page": page, "count": 200})
            for item in result.items:
                if item.id is not None:
                    active_subs[item.id] = item
            if not result.has_next:
                break
            page += 1

        task_states = self._latest_search_task_states(active_subs.keys())
        history_keys = self._history_album_keys()
        chain = SubscribeChain()

        def get_subscription(sid):
            return active_subs.get(sid)

        def get_search_task_state(sid):
            return task_states.get(int(sid)) if sid else None

        def is_in_history(_gkey, album):
            return media_key(album.get("media_source"), album.get("media_id")) in history_keys

        def delete_subscription(sid):
            if hasattr(chain, "delete"):
                chain.delete(sid)
            else:
                from app.db.subscribe_oper import SubscribeOper
                SubscribeOper().delete(sid)
            active_subs.pop(sid, None)

        def has_active_download(_gkey, _album, sub):
            if sub is None:
                return False
            state_val = str(getattr(sub, "state", "") or "").upper()
            if state_val in ("D", "DOWNLOADING"):
                return True
            note = getattr(sub, "note", None)
            if note:
                if isinstance(note, (list, dict, set, tuple)):
                    if len(note) > 0:
                        return True
                elif str(note).strip() not in ("", "[]", "{}"):
                    return True
            total = getattr(sub, "total_episode", None)
            lack = getattr(sub, "lack_episode", None)
            if isinstance(total, int) and total > 0 and isinstance(lack, int) and 0 <= lack < total:
                return True
            return False

        def _on_delete_error(gkey, sid, exc):
            logger.warning(f"专辑订阅维护删除失败（key={gkey}, sid={sid}）：{str(exc)[:180]}")

        res = retire_unfound_albums(
            self._state,
            now=now,
            give_up_hours=float(self._config.get("give_up_hours", 2) or 0),
            get_subscription=get_subscription,
            delete_subscription=delete_subscription,
            has_active_download=has_active_download,
            save=self._save,
            get_search_task_state=get_search_task_state,
            is_in_history=is_in_history,
            retire_after_search=True,
            on_delete_error=_on_delete_error,
        )
        self._state["last_retirement"] = {"at": now, **res}
        if res["retired"] or res["completed"]:
            logger.info(
                f"专辑订阅维护：退场未命中 {res['retired']} 张，已入库结单 {res['completed']} 张，保留在途 {res['active']} 张"
            )
        return res

    def cleanup_legacy_recordings(self):
        """清理 v1 遗留的 QQ/网易云单曲订阅（music_type=recording），平滑过渡到 v2 整专订阅。"""
        removed = 0
        failed = 0
        chain = SubscribeChain()
        page = 1
        legacy_ids = []
        while True:
            result = list_subscriptions({"media_types": [MediaType.MUSIC]}, {"page": page, "count": 200})
            for item in result.items:
                if (
                    str(item.media_source or "") in MUSIC_SOURCES
                    and getattr(item, "music_type", None) == "recording"
                    and item.id is not None
                ):
                    legacy_ids.append(item.id)
            if not result.has_next:
                break
            page += 1
        for sid in legacy_ids:
            try:
                if hasattr(chain, "delete"):
                    chain.delete(sid)
                else:
                    from app.db.subscribe_oper import SubscribeOper
                    SubscribeOper().delete(sid)
                removed += 1
            except Exception as exc:
                failed += 1
                logger.warning(f"清理旧单曲订阅 {sid} 失败：{str(exc)[:180]}")
        # Reset any track still pointing at deleted recording subscriptions back to pending so album aggregation takes over.
        if removed:
            self._state = self.get_data(self.STATE_KEY) or self._state
            for item in (self._state.get("tracks") or {}).values():
                if item.get("status") == "subscribed":
                    item["status"] = "pending"
                    item["subscription_id"] = None
            aggregate_albums(self._state, time.time())
            self._save(self._state)
        return {"success": True, "removed": removed, "failed": failed}

    def retry_not_found(self):
        """重置所有已跳过（not_found）专辑为待订阅。"""
        if self._stop.is_set():
            return {"success": False, "message": "插件已停止"}
        directory = self.get_data_path()
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "sync.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"success": False, "message": "已有同步任务运行中"}
            self._state = self.get_data(self.STATE_KEY) or {"version": 3, "tracks": {}, "albums": {}}
            reopened = reopen_not_found_albums(self._state, now=time.time(), cooldown_days=0, force=True)
            self._save(self._state)
            return {"success": True, "reopened": reopened, **summary(self._state)}

    # ── Decoupled 4-Stage Sync Orchestrator ─────────────────────────────────

    def sync(self):
        """四层解耦同步：上游拉取失败绝不阻断飞牛对账与专辑补库。"""
        if not self.get_state() or self._stop.is_set():
            return {"success": False, "message": "插件未启用"}
        directory = self.get_data_path()
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "sync.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"success": False, "message": "已有同步任务运行中"}
            self._state = self.get_data(self.STATE_KEY) or {"version": 3, "tracks": {}, "albums": {}}
            try:
                started = time.perf_counter()
                now = time.time()
                pids = []
                if str(self._config.get("playlist_urls") or "").strip():
                    pids.extend(playlist_ids(self._config["playlist_urls"], self._resolve_playlist_id))
                if str(self._config.get("netease_playlist_urls") or "").strip():
                    pids.extend(
                        media_key("netease", pid)
                        for pid in playlist_ids(self._config["netease_playlist_urls"], netease_playlist_id)
                    )
                if not pids:
                    raise PlaylistError("请至少填写一个 QQ 或网易云音乐歌单")

                # Stage 1: Desired Playlist Refresh (fault-isolated!)
                snapshots, playlist_errors = self._fetch_playlists(pids)
                fetched = time.perf_counter()
                if self._stop.is_set():
                    raise PlaylistError("插件已停止，保留上次完整快照")
                self._state = merge_playlists(self._state, snapshots, playlist_errors, pids, now)
                self._save(self._state)

                # Only abort if BOTH fetch failed AND we have zero cached tracks.
                if not snapshots and not self._state.get("tracks"):
                    return {"success": False, **summary(self._state)}

                # Stage 2: Direct Feiniu Music Reconciliation (or local mutagen fallback)
                fnmusic_result = None
                if self._config.get("fnmusic_enabled") and not self._stop.is_set():
                    fnmusic_result = self._sync_fnmusic_state(now=now)
                if not (fnmusic_result and fnmusic_result.get("success")) and not self._stop.is_set():
                    library = self._library_index()
                    self._mark_library_tracks(library)

                aggregate_albums(self._state, now)
                self._save(self._state)
                reconciled = time.perf_counter()

                if self._config.get("dry_run"):
                    self._state["last_sync"] = time.time()
                    self._save(self._state)
                    return {
                        "success": True,
                        "dry_run": True,
                        "created": 0,
                        "fnmusic": fnmusic_result,
                        "partial_success": bool(playlist_errors),
                        **summary(self._state),
                    }

                # Stage 3: Maintain / Retire Album Subscriptions
                retirement = self.maintain_subscriptions(now=now)
                cooldown_days = int(self._config.get("not_found_cooldown_days") or 0)
                reopened = 0
                if cooldown_days > 0 and not self._stop.is_set():
                    reopened = reopen_not_found_albums(self._state, now=now, cooldown_days=cooldown_days, force=False)
                    if reopened:
                        self._save(self._state)

                # Stage 4: Create Native Album Subscriptions up to Budget & Queue Search
                existing_albums = self._existing_album_subscriptions()
                max_active = int(self._config.get("max_active_subscriptions") or 0)
                batch_limit = int(self._config.get("batch_limit") or 0)
                if max_active > 0 or batch_limit > 0:
                    active_count = len(self._active_album_subscription_keys())
                    budget = compute_subscribe_budget(active_count, max_active, batch_limit)
                else:
                    budget = 0

                if (max_active > 0 or batch_limit > 0) and budget <= 0:
                    created = 0
                else:
                    created = process_pending_albums(
                        self._state,
                        now=now,
                        limit=budget,
                        existing_albums=existing_albums,
                        subscribe_album=self._subscribe_album,
                        save=self._save,
                        stopped=self._stop.is_set,
                        workers=self._config["subscribe_workers"],
                    )
                subscribed = time.perf_counter()

                search_queued = 0
                if self._config.get("immediate_search") and not self._stop.is_set():
                    search_queued = self._queue_album_search()

                self._state["last_metrics"] = {
                    "fetch_seconds": round(fetched - started, 3),
                    "reconcile_seconds": round(reconciled - fetched, 3),
                    "subscribe_seconds": round(subscribed - reconciled, 3),
                    "total_seconds": round(time.perf_counter() - started, 3),
                    "created": created,
                    "search_queued": search_queued,
                    "retired": retirement["retired"],
                    "completed": retirement["completed"],
                    "reopened": reopened,
                    "fnmusic_added": fnmusic_result.get("added", 0) if fnmusic_result else 0,
                    "fnmusic_discovered": fnmusic_result.get("discovered", 0) if fnmusic_result else 0,
                }
                self._state["last_sync"] = time.time()
                self._save(self._state)
                info = summary(self._state)
                logger.info(
                    f"音乐歌单同步完成：歌单 {len(snapshots)}/{len(pids)} 成功，"
                    f"追踪 {info['tracked']} 首，飞牛已同步 {info['fnmusic_synced']} 首，"
                    f"新增专辑订阅 {created} 张，待排期专辑 {info['albums']['pending']} 张"
                )
                return {
                    "success": True,
                    "created": created,
                    "search_queued": search_queued,
                    "retired": retirement["retired"],
                    "completed": retirement["completed"],
                    "reopened": reopened,
                    "fnmusic": fnmusic_result,
                    "partial_success": bool(playlist_errors),
                    **info,
                }
            except PlaylistError as error:
                self._state["last_error"] = str(error)
                self._save(self._state)
                logger.warning(f"音乐歌单同步未完成：{error}")
                return {"success": False, "message": str(error), **summary(self._state)}

    # ── API & UI Endpoints ──────────────────────────────────────────────────

    def status(self):
        state = self.get_data(self.STATE_KEY) or self._state
        fn_state = state.get("fnmusic") if isinstance(state.get("fnmusic"), dict) else {}
        fn_configured = bool(
            str(self._config.get("fnmusic_host") or "").strip()
            and str(self._config.get("fnmusic_username") or "").strip()
            and str(self._config.get("fnmusic_password") or "")
        )
        return {
            "success": True,
            "version": self.plugin_version,
            "mode": "native_album_subscription",
            "enabled": self.get_state(),
            "dry_run": bool(self._config.get("dry_run")),
            "resolved_settings": self._resolved_settings(),
            "interval_minutes": self._config["interval"],
            "subscribe_workers": self._config["subscribe_workers"],
            "max_active_subscriptions": self._config["max_active_subscriptions"],
            "batch_limit": self._config["batch_limit"],
            "subscribe_sites": list(self._config.get("subscribe_sites") or []),
            "give_up_hours": self._config["give_up_hours"],
            "not_found_cooldown_days": self._config["not_found_cooldown_days"],
            "last_retirement": state.get("last_retirement"),
            "fnmusic_enabled": bool(self._config.get("fnmusic_enabled")),
            "fnmusic_configured": fn_configured,
            "fnmusic_playlist_name": self._config["fnmusic_playlist_name"],
            "fnmusic_last_sync": fn_state.get("last_sync_at"),
            "fnmusic_last_error": redact_secrets(fn_state.get("last_error") or "", self._fnmusic_secrets()),
            "fnmusic_total_library_tracks": fn_state.get("total_library_tracks", 0),
            "immediate_search": bool(self._config.get("immediate_search", True)),
            "metrics": state.get("last_metrics"),
            "last_search": state.get("last_search"),
            **summary(state),
        }

    def get_api(self):
        return [
            {"path": "/sync", "endpoint": self.sync, "methods": ["POST"], "auth": "apikey", "summary": "立即同步歌单与专辑订阅"},
            {"path": "/status", "endpoint": self.status, "methods": ["GET"], "auth": "apikey", "summary": "读取歌单与飞牛音乐同步状态"},
            {"path": "/sync_fnmusic", "endpoint": self.sync_fnmusic, "methods": ["POST"], "auth": "apikey", "summary": "立即直连飞牛曲库同步目标歌单"},
            {"path": "/retry_not_found", "endpoint": self.retry_not_found, "methods": ["POST"], "auth": "apikey", "summary": "重置未搜到专辑以重新订阅搜索"},
            {"path": "/cleanup_legacy_recordings", "endpoint": self.cleanup_legacy_recordings, "methods": ["POST"], "auth": "apikey", "summary": "清理 v1 遗留单曲订阅"},
            {"path": "/page_data", "endpoint": self.page_data, "methods": ["GET"], "auth": "bear", "summary": "歌单页面数据"},
            {"path": "/page_downloads", "endpoint": self.page_downloads, "methods": ["GET"], "auth": "bear", "summary": "歌单页面状态刷新"},
            {"path": "/page_sync", "endpoint": self.sync, "methods": ["POST"], "auth": "bear", "summary": "从页面立即同步"},
            {"path": "/page_sync_fnmusic", "endpoint": self.sync_fnmusic, "methods": ["POST"], "auth": "bear", "summary": "从页面立即同步飞牛音乐歌单"},
            {"path": "/page_retry_not_found", "endpoint": self.retry_not_found, "methods": ["POST"], "auth": "bear", "summary": "从页面重置未搜到专辑"},
        ]

    def page_data(self):
        state = self.get_data(self.STATE_KEY) or {"tracks": {}, "albums": {}}
        if isinstance(state.get("fnmusic"), dict) and state["fnmusic"].get("last_error"):
            state = dict(state)
            state["fnmusic"] = {
                **state["fnmusic"],
                "last_error": redact_secrets(state["fnmusic"]["last_error"], self._fnmusic_secrets()),
            }
        try:
            settings = self._resolved_settings()
        except Exception:
            settings = {"error": "MP 默认下载器或音乐目录暂时无法读取"}
        lifecycle = song_lifecycle(state)
        return page_projection(
            state,
            summary(state),
            self._config,
            settings,
            lifecycle,
            image_url=SecurityUtils.sign_url,
        )

    def page_downloads(self):
        state = self.get_data(self.STATE_KEY) or {"tracks": {}, "albums": {}}
        lifecycle = song_lifecycle(state)
        return {
            "success": True,
            "downloads": [],
            "song_states": lifecycle["states"],
            "status_counts": lifecycle["counts"],
            "status_updated_at": time.time(),
            "status_warning": "",
        }

    def get_render_mode(self):
        return "vue", "dist/assets"

    def get_form(self):
        fields = [
            ("VSwitch", "enabled", "启用持续同步", {}),
            ("VSwitch", "dry_run", "只预览歌单与同步飞牛歌单，暂不创建 PT 订阅", {}),
            ("VTextarea", "playlist_urls", "QQ 音乐歌单：每行一个链接或 ID", {"rows": 4, "autoGrow": True}),
            ("VTextarea", "netease_playlist_urls", "网易云音乐歌单：每行一个链接或 ID", {"rows": 4, "autoGrow": True}),
            ("VTextField", "interval", "同步间隔（分钟，推荐 15）", {"type": "number"}),
            ("VTextField", "subscribe_workers", "同时创建订阅数（1–8，推荐 4）", {"type": "number"}),
            ("VSwitch", "immediate_search", "建好专辑订阅后立即搜索下载", {}),
            ("VTextField", "max_active_subscriptions", "在途首次搜索并发上限（推荐 8，0 = 不限）", {"type": "number", "min": 0, "max": 1000}),
            ("VTextField", "batch_limit", "每轮最多新增专辑订阅数（推荐 8，0 = 不限）", {"type": "number", "min": 0, "max": 1000}),
            ("VTextField", "subscribe_sites", "限定订阅站点 ID（逗号分隔，留空跟随 MP）", {"placeholder": "例如：2, 6, 13, 4, 11, 9, 1"}),
            ("VTextField", "give_up_hours", "搜索卡死兜底退场小时数（搜完无果默认立即退场，推荐 2）", {"type": "number", "min": 0, "max": 8760}),
            ("VTextField", "not_found_cooldown_days", "未命中冷队列复查天数（推荐 7，0 = 仅手动重试）", {"type": "number", "min": 0, "max": 3650}),
            ("VTextField", "downloader", "下载器（留空跟随 MP 默认）", {"placeholder": "使用 MP 音乐订阅或系统默认下载器"}),
            ("VTextField", "save_path", "下载目录（留空跟随 MP 音乐目录）", {"placeholder": "使用设置中的音乐下载目录"}),
            ("VTextField", "library_path", "音乐库目录（留空跟随 MP 音乐目录，仅飞牛不可用时兜底）", {"placeholder": "使用设置中的音乐库目录"}),
            ("VSwitch", "fnmusic_enabled", "启用飞牛音乐歌单同步", {}),
            ("VTextField", "fnmusic_host", "飞牛音乐服务地址", {"placeholder": "http://172.100.0.1:5666"}),
            ("VTextField", "fnmusic_username", "飞牛音乐用户名", {}),
            ("VTextField", "fnmusic_password", "飞牛音乐密码", {"type": "password", "autocomplete": "off"}),
            ("VTextField", "fnmusic_playlist_name", "飞牛音乐合并歌单名称", {"placeholder": "FN"}),
            ("VSwitch", "fnmusic_auto_scan", "入库后自动触发飞牛曲库扫描并退避复核", {}),
        ]
        content = [
            {"component": "VCol", "props": {"cols": 12}, "content": [{"component": c, "props": {"model": m, "label": l, **p}}]}
            for c, m, l, p in fields
        ]
        content.append({
            "component": "VCol",
            "props": {"cols": 12},
            "content": [{
                "component": "VAlert",
                "props": {"type": "info", "variant": "tonal"},
                "text": "v2.1.0：对齐 MoviePilot 原生 N→R 状态机与搜索任务表的非阻塞队列（首次全站搜完无果即刻退场进冷池，零队头阻塞）；专辑元数据剥离 Deluxe/Explicit 装帧后缀并放宽重发年份；飞牛曲库直连对账只增不删进 FN 歌单。",
            }],
        })
        return [{"component": "VForm", "content": [{"component": "VRow", "content": content}]}], {
            "enabled": False,
            "dry_run": True,
            "playlist_urls": self._config.get("playlist_urls", ""),
            "netease_playlist_urls": self._config.get("netease_playlist_urls", ""),
            "interval": 15,
            "subscribe_workers": 4,
            "immediate_search": True,
            "max_active_subscriptions": 8,
            "batch_limit": 8,
            "subscribe_sites": [],
            "give_up_hours": 2,
            "not_found_cooldown_days": 7,
            "downloader": "",
            "save_path": "",
            "library_path": "",
            "fnmusic_enabled": False,
            "fnmusic_host": "",
            "fnmusic_username": "",
            "fnmusic_password": "",
            "fnmusic_playlist_name": "FN",
            "fnmusic_auto_scan": True,
            "fnmusic_remove_missing": False,
        }

    def get_page(self):
        return [{
            "component": "VAlert",
            "props": {"type": "info", "variant": "tonal"},
            "text": "飞牛音乐歌单同步使用 Vue 交互页面展示。若未加载，请刷新插件页面。",
        }]
