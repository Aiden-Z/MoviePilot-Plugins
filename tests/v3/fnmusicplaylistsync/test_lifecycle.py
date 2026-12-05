import importlib.util
from pathlib import Path

ROOT = Path(__file__).parents[3] / "plugins.v3/fnmusicplaylistsync"
spec = importlib.util.spec_from_file_location("fnm_v2_lifecycle", ROOT / "lifecycle.py")
lifecycle_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lifecycle_mod)


def test_lifecycle_projects_v2_album_and_feiniu_states():
    state = {
        "albums": {
            "周杰伦::范特西": {"album": "范特西", "status": "library"},
            "梁博::迷藏": {"album": "迷藏", "status": "subscribed", "subscription_id": 10},
            "未知::无果": {"album": "无果", "status": "not_found"},
            "陈奕迅::认了吧": {"album": "认了吧", "status": "failed", "error": "创建失败"},
            "林俊杰::江南": {"album": "江南", "status": "pending"},
        },
        "tracks": {
            "t1": {"present": True, "status": "library", "album_key": "周杰伦::范特西",
                   "fnmusic_synced": True, "fnmusic_track_guid": "g1", "library_path": "/music/a.flac",
                   "song": {"title": "晴天", "album": "范特西"}},
            "t2": {"present": True, "status": "subscribed", "album_key": "梁博::迷藏",
                   "song": {"title": "融化", "album": "迷藏"}},
            "t3": {"present": True, "status": "not_found", "album_key": "未知::无果",
                   "song": {"title": "无果", "album": "无果"}},
            "t4": {"present": True, "status": "failed", "album_key": "陈奕迅::认了吧",
                   "song": {"title": "淘汰", "album": "认了吧"}},
            "t5": {"present": True, "status": "pending", "album_key": "林俊杰::江南",
                   "song": {"title": "江南", "album": "江南"}},
            "t_absent": {"present": False, "status": "library", "song": {"title": "已移出"}},
        },
    }
    res = lifecycle_mod.song_lifecycle(state)
    assert res["states"]["t1"]["status"] == "library"
    assert "目标歌单" in res["states"]["t1"]["status_message"]
    assert res["states"]["t2"]["status"] == "searching"
    assert res["states"]["t2"]["status_label"] == "专辑订阅中"
    assert res["states"]["t3"]["status"] == "not_found"
    assert res["states"]["t4"]["status"] == "failed"
    assert res["states"]["t4"]["status_message"] == "创建失败"
    assert res["states"]["t5"]["status"] == "pending"
    assert "t_absent" not in res["states"]
    assert res["counts"] == {"library": 1, "searching": 1, "not_found": 1, "failed": 1, "pending": 1}
