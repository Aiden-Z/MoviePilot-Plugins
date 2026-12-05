"""Read-only projections for the plugin page; no subscription or download writes."""

from collections import Counter


def album_cards(state, limit=12):
    """Project active and recently updated album subscriptions for the plugin dashboard."""
    tracks = state.get("tracks") or {}
    albums = [alb for alb in (state.get("albums") or {}).values() if alb.get("present")]
    priority_rank = {"subscribed": 0, "failed": 1, "pending": 2, "not_found": 3, "library": 4}
    albums.sort(
        key=lambda a: (
            priority_rank.get(a.get("status") or "pending", 5),
            -len(a.get("track_mids") or []),
            -(float(a.get("synced_at") or a.get("first_seen") or 0)),
        )
    )
    cards = []
    for alb in albums[:limit]:
        mids = [m for m in (alb.get("track_mids") or []) if m in tracks and tracks[m].get("present")]
        in_lib = sum(1 for m in mids if tracks[m].get("status") == "library")
        cards.append({
            "key": alb.get("key", ""),
            "album": alb.get("album", ""),
            "artist": alb.get("artist", ""),
            "artists": list(alb.get("artists") or []),
            "year": alb.get("year"),
            "status": alb.get("status") or "pending",
            "subscription_id": alb.get("subscription_id"),
            "playlist_tracks": len(mids),
            "library_tracks": in_lib,
            "error": alb.get("error", ""),
            "synced_at": alb.get("synced_at"),
        })
    return cards


def page_projection(
    state,
    overview,
    config,
    settings,
    lifecycle=None,
    *,
    image_url=None,
):
    songs = []
    for mid, item in (state.get("tracks") or {}).items():
        if not item.get("present"):
            continue
        song = item.get("song") or {}
        base_status = {"subscribed": "searching"}.get(item.get("status"), item.get("status", "pending"))
        songs.append({
            "id": mid,
            "title": song.get("title", ""),
            "artists": list(song.get("artists") or []),
            "album": song.get("album", ""),
            "subscription_status": item.get("status", "pending"),
            "status": base_status,
            "playlist_ids": list(item.get("playlist_ids") or []),
            "fnmusic_synced": bool(item.get("fnmusic_synced")),
            **(lifecycle or {}).get("states", {}).get(mid, {}),
        })

    playlists = [
        {key: entry.get(key) for key in ("id", "title", "source", "cover_url", "total", "last_fetch", "last_error")}
        for entry in (overview.get("playlists") or [])
    ]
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
        "overview": {
            key: overview.get(key, 0)
            for key in (
                "tracked", "subscribed", "library", "pending", "failed", "not_found",
                "fnmusic_synced", "albums", "last_sync", "last_fetch", "last_error",
            )
        },
        "enabled": bool(config.get("enabled")),
        "dry_run": bool(config.get("dry_run")),
        "interval_minutes": config.get("interval", 60),
        "immediate_search": bool(config.get("immediate_search", True)),
        "max_active_subscriptions": config.get("max_active_subscriptions", 40),
        "batch_limit": config.get("batch_limit", 20),
        "subscribe_sites": list(sites) if isinstance(sites, (list, tuple)) else [],
        "give_up_hours": config.get("give_up_hours", 12),
        "not_found_cooldown_days": config.get("not_found_cooldown_days", 0),
        "fnmusic": {
            "enabled": bool(config.get("fnmusic_enabled")),
            "configured": fn_configured,
            "playlist_name": str(config.get("fnmusic_playlist_name") or "FN").strip() or "FN",
            "auto_scan": bool(config.get("fnmusic_auto_scan", True)),
            "remove_missing": False,
            "last_sync": fn_state.get("last_sync_at"),
            "last_error": str(fn_state.get("last_error") or ""),
            "synced": overview.get("fnmusic_synced", 0),
            "total_library_tracks": fn_state.get("total_library_tracks", 0),
        },
        "playlists": playlists,
        "albums": album_cards(state),
        "songs": songs,
        "status_counts": dict(Counter(song["status"] for song in songs)),
        "status_updated_at": None,
        "status_warning": "",
        "unavailable": len((overview.get("playlist") or {}).get("unavailable") or []),
        "settings": {
            key: (settings or {}).get(key)
            for key in ("downloader", "save_path", "library_path", "follow_mp", "transfer_type", "error")
        },
        "downloads": [],
        "checks": [],
    }
