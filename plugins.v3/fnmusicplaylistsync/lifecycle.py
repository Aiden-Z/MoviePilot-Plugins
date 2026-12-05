"""Project per-song lifecycle from Feiniu Music reconciliation and native album subscriptions."""

from collections import Counter


def _state(status, label, message="", progress=None, tone="muted"):
    return {
        "status": status,
        "status_label": label,
        "status_message": message,
        "progress": progress,
        "status_tone": tone,
    }


def song_lifecycle(state, **_legacy_kwargs):
    """Derive clean per-song display status from the persisted v2 track & album ledger."""
    tracks = {mid: item for mid, item in (state.get("tracks") or {}).items() if item.get("present")}
    albums = state.get("albums") or {}
    states = {}
    library_files = {}

    for mid, item in tracks.items():
        status = item.get("status") or "pending"
        album = albums.get(item.get("album_key") or "") or {}
        album_name = album.get("album") or (item.get("song") or {}).get("album") or ""

        if status == "library":
            if item.get("library_path"):
                library_files[mid] = {"path": item["library_path"], "storage": "local"}
            if item.get("fnmusic_synced"):
                msg = "已在飞牛音乐曲库中并同步至目标歌单"
            elif item.get("fnmusic_track_guid"):
                msg = "已在飞牛音乐曲库中"
            else:
                msg = "已确认音乐库中的歌曲文件"
            states[mid] = _state("library", "已入库", msg, tone="green")
        elif status == "not_found":
            msg = f"所属专辑《{album_name}》搜索超时未命中，已自动跳过" if album_name else "所属专辑搜索超时未命中，已自动跳过"
            states[mid] = _state("not_found", "未搜到已跳过", msg, tone="muted")
        elif status == "subscribed":
            msg = f"已按专辑《{album_name}》订阅，等待 MoviePilot 原生搜索下载" if album_name else "已创建原生专辑订阅，等待搜索下载"
            states[mid] = _state("searching", "专辑订阅中", msg, tone="purple")
        elif status == "failed":
            err = item.get("error") or album.get("error") or "专辑订阅创建失败，将在下轮自动重试"
            states[mid] = _state("failed", "等待重试", err, tone="warn")
        else:
            msg = f"等待为专辑《{album_name}》分配订阅配额" if album_name else "等待创建原生专辑订阅"
            states[mid] = _state("pending", "待订阅", msg, tone="muted")

    return {
        "states": states,
        "counts": dict(Counter(row["status"] for row in states.values())),
        "library_files": library_files,
    }
