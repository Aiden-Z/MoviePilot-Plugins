"""Read-only projections for the plugin page; no subscription or download writes."""

import math
from collections import Counter
from pathlib import PurePosixPath


def download_cards(registry, tracks, read_download=None):
    cards = []
    for torrent_hash, entry in sorted(registry.items(), key=lambda pair: pair[1].get("at", 0), reverse=True)[:6]:
        songs = [tracks[mid].get("song", {}) for mid in entry.get("matches", {}) if mid in tracks]
        albums = list(dict.fromkeys(song.get("album") for song in songs if song.get("album")))
        artists = list(dict.fromkeys(artist for song in songs for artist in song.get("artists", [])))
        card = {
            "id": torrent_hash, "title": albums[0] if len(albums) == 1 else "歌单选曲",
            "artists": artists, "resource": entry.get("title", ""),
            "files": [PurePosixPath(name).name for name in entry.get("files", [])],
            "selected": len(entry.get("files", [])), "total": entry.get("audio_count"),
            "phase": entry.get("phase", ""), "error": entry.get("error", ""),
            "download_mode": entry.get("download_mode", "selected"),
            "cleanup": {key: entry.get("cleanup", {}).get(key) for key in
                        ("state", "ready_at", "due_at", "seed_seconds", "deleted", "finished_at", "error")},
            "at": entry.get("at"), "state": None, "progress": None, "live_error": "",
        }
        if read_download:
            try:
                live = read_download(torrent_hash)
                if not live.get("success"):
                    raise ValueError("download unavailable")
                card["state"] = live.get("state")
                progress = live.get("progress")
                if isinstance(progress, (int, float)) and math.isfinite(progress):
                    card["progress"] = max(0, min(1, progress))
            except Exception:
                card["live_error"] = "暂时无法读取下载器进度，可稍后刷新"
        cards.append(card)
    return cards


def page_projection(state, overview, config, settings, registry, checks, adapter_error="", lifecycle=None, *, image_url=None, downloader_status=None):
    songs = []
    for mid, item in state.get("tracks", {}).items():
        if not item.get("present"):
            continue
        song = item.get("song", {})
        base_status = {"subscribed": "searching", "library": "unknown"}.get(item.get("status"), item.get("status", "pending"))
        songs.append({"id": mid, "title": song.get("title", ""), "artists": list(song.get("artists", [])),
                      "album": song.get("album", ""), "subscription_status": item.get("status", "pending"),
                      "status": base_status, "playlist_ids": list(item.get("playlist_ids", [])),
                      "fnmusic_synced": bool(item.get("fnmusic_synced")),
                      **(lifecycle or {}).get("states", {}).get(mid, {})})
    playlists = [{key: entry.get(key) for key in ("id", "title", "source", "cover_url", "total", "last_fetch", "last_error")}
                 for entry in overview.get("playlists", [])]
    if image_url:
        for playlist in playlists:
            if playlist.get("cover_url"):
                playlist["cover_url"] = image_url(playlist["cover_url"])
    fn_state = state.get("fnmusic") if isinstance(state.get("fnmusic"), dict) else {}
    fn_configured = bool(
        str(config.get("fnmusic_host") or "").strip()
        and str(config.get("fnmusic_username") or "").strip()
        and str(config.get("fnmusic_password") or "")
    )
    sites = config.get("subscribe_sites")
    return {
        "success": True,
        "overview": {key: overview.get(key, 0) for key in
                     ("tracked", "subscribed", "library", "pending", "failed", "not_found", "fnmusic_synced",
                      "last_sync", "last_fetch", "last_error")},
        "enabled": bool(config.get("enabled")), "dry_run": bool(config.get("dry_run")),
        "interval_minutes": config.get("interval", 60), "immediate_search": bool(config.get("immediate_search")),
        "unselected_cleanup_days": config.get("unselected_cleanup_days", 0),
        "max_active_subscriptions": config.get("max_active_subscriptions", 20),
        "batch_limit": config.get("batch_limit", 10),
        "subscribe_sites": list(sites) if isinstance(sites, (list, tuple)) else [],
        "give_up_days": config.get("give_up_days", 3),
        "not_found_cooldown_days": config.get("not_found_cooldown_days", 0),
        "fnmusic": {
            "enabled": bool(config.get("fnmusic_enabled")),
            "configured": fn_configured,
            "playlist_name": str(config.get("fnmusic_playlist_name") or "FN").strip() or "FN",
            "auto_scan": bool(config.get("fnmusic_auto_scan", True)),
            "remove_missing": bool(config.get("fnmusic_remove_missing", False)),
            "last_sync": fn_state.get("last_sync_at"),
            "last_error": str(fn_state.get("last_error") or ""),
            "synced": overview.get("fnmusic_synced", 0),
        },
        "adapter_error": adapter_error, "playlists": playlists, "songs": songs,
        "downloader_status": downloader_status or {},
        "status_counts": dict(Counter(song["status"] for song in songs)),
        "status_updated_at": None, "status_warning": "",
        "unavailable": len(overview.get("playlist", {}).get("unavailable", [])),
        "settings": {key: settings.get(key) for key in
                     ("downloader", "save_path", "library_path", "follow_mp", "transfer_type", "error")},
        "downloads": download_cards(registry, state.get("tracks", {})),
        "checks": [{key: check.get(key) for key in ("at", "title", "allowed", "reason")}
                   for check in checks if check.get("version")][-8:][::-1],
    }
