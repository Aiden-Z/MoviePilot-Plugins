"""专辑级订阅批处理预算、已完成结单与超时未搜到自动退场逻辑；不依赖 MP 运行环境。"""

from collections.abc import Mapping

SECONDS_PER_HOUR = 3600
SECONDS_PER_DAY = 86400


def _sub_field(sub, key: str, default=None):
    if sub is None:
        return default
    if isinstance(sub, Mapping):
        return sub.get(key, default)
    return getattr(sub, key, default)


def _has_field(sub, key: str) -> bool:
    if sub is None:
        return False
    if isinstance(sub, Mapping):
        return key in sub
    return hasattr(sub, key)


def _norm_field_str(val) -> str:
    if val is None:
        return ""
    return str(getattr(val, "value", val) or "")


def _is_owned_album_subscription(album: dict, sub) -> bool:
    """仅操作本插件创建的音乐专辑订阅（media_source/media_id/music_type=album/best_version=False）。"""
    if sub is None:
        return False
    if _has_field(sub, "music_type") and _sub_field(sub, "music_type") != "album":
        return False
    if _has_field(sub, "best_version") and bool(_sub_field(sub, "best_version")):
        return False
    expected_source = str(album.get("media_source") or "")
    expected_id = str(album.get("media_id") or "")
    if _has_field(sub, "media_source") and _norm_field_str(_sub_field(sub, "media_source")) != expected_source:
        return False
    if _has_field(sub, "media_id") and _norm_field_str(_sub_field(sub, "media_id")) != expected_id:
        return False
    return True


def compute_subscribe_budget(active_count: int, max_active: int, batch_limit: int) -> int:
    """计算本轮允许新增的专辑订阅数量。"""
    active = max(0, int(active_count or 0))
    cap = int(max_active or 0)
    batch = int(batch_limit or 0)
    if cap > 0:
        remaining = max(0, cap - active)
        return min(remaining, batch) if batch > 0 else remaining
    return batch if batch > 0 else 0


def _mirror_album_status(state: dict, album: dict) -> None:
    tracks = state.get("tracks") or {}
    astatus = album.get("status") or "pending"
    sid = album.get("subscription_id")
    for mid in album.get("track_mids") or []:
        item = tracks.get(mid)
        if not item or not item.get("present") or item.get("status") == "library":
            continue
        item["status"] = astatus
        item["subscription_id"] = sid if astatus == "subscribed" else None
        if astatus == "not_found":
            item["not_found_at"] = album.get("not_found_at")
            item["search_pending"] = False
            item["error"] = ""
        elif astatus == "pending":
            item.pop("not_found_at", None)
            item["error"] = ""


def retire_unfound_albums(
    state: dict,
    *,
    now: float,
    give_up_hours: float,
    get_subscription,
    delete_subscription,
    has_active_download,
    save,
    on_delete_error=None,
) -> dict:
    """维护在途专辑订阅：
    1. 专辑内所有歌单曲目均已入飞牛/曲库 -> 清理原订阅并标为 library（completed++）；
    2. 已完成主动搜索且超过 give_up_hours 且无在途下载 -> 删除 MP 订阅并标为 not_found（retired++），立刻腾出名额；
    3. 外部已删除/消失的孤儿订阅 -> 清理 subscription_id，避免永久占用配额。
    """
    retired = 0
    completed = 0
    active = 0
    tracks = state.get("tracks") or {}
    give_up = float(give_up_hours or 0)
    give_up_seconds = give_up * SECONDS_PER_HOUR if give_up > 0 else 0

    for gkey, album in (state.get("albums") or {}).items():
        if album.get("status") != "subscribed":
            continue
        present_mids = [m for m in (album.get("track_mids") or []) if m in tracks and tracks[m].get("present")]
        all_in_library = bool(present_mids) and all(tracks[m].get("status") == "library" for m in present_mids)
        sid = album.get("subscription_id")

        if all_in_library:
            if sid and get_subscription and delete_subscription:
                sub = get_subscription(sid)
                if sub is not None and _is_owned_album_subscription(album, sub):
                    try:
                        delete_subscription(sid)
                    except Exception as exc:
                        if on_delete_error:
                            on_delete_error(gkey, sid, exc)
            album.update(status="library", subscription_id=None, search_pending=False, error="")
            save(state)
            completed += 1
            continue

        if not sid:
            album.update(status="pending", search_pending=False)
            _mirror_album_status(state, album)
            save(state)
            continue

        sub = get_subscription(sid) if get_subscription else None
        if sub is None:
            # Subscription was completed or removed externally in MoviePilot.
            if has_active_download and has_active_download(gkey, album, None):
                active += 1
                continue
            synced_at = float(album.get("synced_at") or album.get("first_seen") or now)
            if give_up_seconds > 0 and (float(now) - synced_at) >= give_up_seconds:
                album.update(status="not_found", subscription_id=None, not_found_at=now, search_pending=False, error="")
                _mirror_album_status(state, album)
                save(state)
                retired += 1
            else:
                album.update(status="pending", subscription_id=None, search_pending=False)
                _mirror_album_status(state, album)
                save(state)
            continue

        if give_up_seconds <= 0:
            active += 1
            continue

        synced_at = float(album.get("synced_at") or album.get("first_seen") or now)
        if (float(now) - synced_at) < give_up_seconds:
            active += 1
            continue

        if not _sub_field(sub, "last_search"):
            active += 1
            continue

        if not _is_owned_album_subscription(album, sub):
            active += 1
            continue

        if has_active_download and has_active_download(gkey, album, sub):
            active += 1
            continue

        try:
            delete_subscription(sid)
        except Exception as exc:
            if on_delete_error:
                on_delete_error(gkey, sid, exc)
            active += 1
            continue

        album.update(
            status="not_found",
            subscription_id=None,
            not_found_at=now,
            search_pending=False,
            error="",
        )
        _mirror_album_status(state, album)
        save(state)
        retired += 1

    return {"retired": retired, "completed": completed, "active": active}


def reopen_not_found_albums(state: dict, *, now: float, cooldown_days: int = 0, force: bool = False) -> int:
    """将冷却期满或手动重置的未搜到专辑重新放回 pending 队列。"""
    cooldown = float(cooldown_days or 0)
    if not force and cooldown <= 0:
        return 0
    cooldown_seconds = cooldown * SECONDS_PER_DAY
    reopened = 0
    for album in (state.get("albums") or {}).values():
        if album.get("status") != "not_found" or album.get("present") is False:
            continue
        if not force:
            not_found_at = album.get("not_found_at")
            if not_found_at is None or (float(now) - float(not_found_at)) < cooldown_seconds:
                continue
        album["status"] = "pending"
        album["subscription_id"] = None
        album["error"] = ""
        album.pop("not_found_at", None)
        album.pop("retry_at", None)
        _mirror_album_status(state, album)
        reopened += 1
    return reopened
