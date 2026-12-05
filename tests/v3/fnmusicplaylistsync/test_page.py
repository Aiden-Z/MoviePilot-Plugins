import importlib.util
from pathlib import Path

ROOT = Path(__file__).parents[3] / "plugins.v3/fnmusicplaylistsync"
spec = importlib.util.spec_from_file_location("fnm_v2_page", ROOT / "page.py")
page = importlib.util.module_from_spec(spec)
spec.loader.exec_module(page)


def test_page_projection_exposes_albums_feiniu_and_signed_playlist_covers():
    state = {
        "tracks": {
            "q1": {
                "present": True,
                "status": "library",
                "fnmusic_synced": True,
                "playlist_ids": ["1"],
                "song": {"title": "晴天", "artists": ["周杰伦"], "album": "叶惠美"},
            },
            "q2": {
                "present": True,
                "status": "subscribed",
                "playlist_ids": ["1"],
                "song": {"title": "融化", "artists": ["梁博"], "album": "迷藏"},
            },
        },
        "albums": {
            "梁博::迷藏": {
                "key": "梁博::迷藏",
                "album": "迷藏",
                "artist": "梁博",
                "artists": ["梁博"],
                "year": 2015,
                "status": "subscribed",
                "subscription_id": 77,
                "track_mids": ["q2"],
                "present": True,
            },
            "周杰伦::叶惠美": {
                "key": "周杰伦::叶惠美",
                "album": "叶惠美",
                "artist": "周杰伦",
                "artists": ["周杰伦"],
                "year": 2003,
                "status": "library",
                "track_mids": ["q1"],
                "present": True,
            },
        },
        "fnmusic": {"last_sync_at": 1234.0, "last_error": "", "total_library_tracks": 7000},
    }
    overview = {
        "tracked": 2,
        "library": 1,
        "subscribed": 1,
        "pending": 0,
        "failed": 0,
        "not_found": 0,
        "fnmusic_synced": 1,
        "albums": {"total": 2, "subscribed": 1, "library": 1, "pending": 0, "failed": 0, "not_found": 0},
        "playlists": [{"id": "1", "title": "FN", "source": "qqmusic", "cover_url": "https://y.gtimg.cn/a.jpg", "total": 2}],
    }
    config = {
        "enabled": True,
        "dry_run": False,
        "interval": 60,
        "max_active_subscriptions": 40,
        "batch_limit": 20,
        "subscribe_sites": [2, 6],
        "give_up_hours": 12,
        "not_found_cooldown_days": 0,
        "fnmusic_enabled": True,
        "fnmusic_host": "http://172.100.0.1:5666",
        "fnmusic_username": "u",
        "fnmusic_password": "p",
        "fnmusic_playlist_name": "FN",
    }
    proj = page.page_projection(
        state,
        overview,
        config,
        {"downloader": "下载器1", "save_path": "/music", "library_path": "/lib"},
        image_url=lambda u: f"signed:{u}",
    )
    assert proj["success"] is True
    assert proj["give_up_hours"] == 12
    assert proj["fnmusic"]["total_library_tracks"] == 7000
    assert proj["playlists"][0]["cover_url"] == "signed:https://y.gtimg.cn/a.jpg"
    assert proj["albums"][0]["album"] == "迷藏"
    assert proj["albums"][0]["status"] == "subscribed"
    assert proj["status_counts"] == {"library": 1, "searching": 1}
