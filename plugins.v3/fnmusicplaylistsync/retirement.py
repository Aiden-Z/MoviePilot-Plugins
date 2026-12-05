"""订阅批处理预算与长期未搜到订阅自动退役逻辑；不依赖 MP 运行环境。"""

from collections.abc import Mapping

SECONDS_PER_DAY = 86400


def _sub_field(sub, key: str, default=None):
    """Read a field from either a dict/Mapping or an attribute-based ORM object."""
    if sub is None:
        return default
    if isinstance(sub, Mapping):
        return sub.get(key, default)
    return getattr(sub, key, default)


def _has_field(sub, key: str) -> bool:
    """Return True when `sub` explicitly provides field/attribute `key`."""
    if sub is None:
        return False
    if isinstance(sub, Mapping):
        return key in sub
    return hasattr(sub, key)


def _norm_field_str(val) -> str:
    if val is None:
        return ""
    return str(getattr(val, "value", val) or "")


def _expected_identity(mid: str, item: dict) -> tuple[str, str]:
    song = item.get("song") or {}
    raw_mid = str(song.get("mid") or mid or "")
    source = str(song.get("source") or ("netease" if raw_mid.startswith("netease:") else "qqmusic"))
    default_id = raw_mid.split(":", 1)[1] if ":" in raw_mid else raw_mid
    source_id = str(song.get("source_id") or default_id)
    return source, source_id


def _is_owned_subscription(state: dict, mid: str, item: dict, sub) -> bool:
    """Verify subscription ownership when `sub` provides recording/source identity fields."""
    if sub is None:
        return False
    if _has_field(sub, "music_type") and _sub_field(sub, "music_type") != "recording":
        return False
    if _has_field(sub, "best_version") and bool(_sub_field(sub, "best_version")):
        return False
    expected_source, expected_id = _expected_identity(mid, item)
    has_source = _has_field(sub, "media_source")
    has_id = _has_field(sub, "media_id")
    if has_source and has_id:
        sub_source = _norm_field_str(_sub_field(sub, "media_source"))
        sub_id = _norm_field_str(_sub_field(sub, "media_id"))
        if not sub_source or not sub_id:
            return False
        if sub_source == expected_source and sub_id == expected_id:
            return True
        aliases = state.get("identity_aliases") or {}
        raw_key = sub_id if sub_source == "qqmusic" else f"{sub_source}:{sub_id}"
        return sub_source in ("qqmusic", "netease") and aliases.get(raw_key, raw_key) == str(mid)
    if has_source and _norm_field_str(_sub_field(sub, "media_source")) != expected_source:
        return False
    if has_id and _norm_field_str(_sub_field(sub, "media_id")) != expected_id:
        return False
    return True


def compute_subscribe_budget(active_count: int, max_active: int, batch_limit: int) -> int:
    """Compute how many new subscriptions may be created in the current sync cycle."""
    active = max(0, int(active_count or 0))
    cap = int(max_active or 0)
    batch = int(batch_limit or 0)
    if cap > 0:
        remaining = max(0, cap - active)
        return min(remaining, batch) if batch > 0 else remaining
    return batch if batch > 0 else 0


def retire_unfound_subscriptions(
    state: dict,
    *,
    now: float,
    give_up_days: int,
    get_subscription,
    delete_subscription,
    has_active_download,
    in_library,
    save,
    on_delete_error=None,
) -> dict:
    """Retire subscribed tracks that remain unfound past give_up_days without in-flight downloads."""
    retired = 0
    completed = 0
    active = 0
    give_up = float(give_up_days or 0)
    give_up_seconds = give_up * SECONDS_PER_DAY if give_up > 0 else 0

    for mid, item in (state.get("tracks") or {}).items():
        if item.get("status") != "subscribed":
            continue
        song = item.get("song") or {}
        library_path = in_library(song) if in_library else None
        if library_path:
            item.update(status="library", library_path=library_path, error="", search_pending=False)
            save(state)
            completed += 1
            continue
        if give_up_seconds <= 0 or item.get("cache_pending"):
            active += 1
            continue
        sid = item.get("subscription_id")
        if not sid:
            active += 1
            continue
        subscribed_at = item.get("synced_at") or item.get("first_seen") or now
        if (float(now) - float(subscribed_at)) < give_up_seconds:
            active += 1
            continue
        sub = get_subscription(sid) if get_subscription else None
        if not _sub_field(sub, "last_search"):
            active += 1
            continue
        if not _is_owned_subscription(state, mid, item, sub):
            active += 1
            continue
        if has_active_download and has_active_download(mid, item, sub):
            active += 1
            continue
        try:
            delete_subscription(sid)
        except Exception as exc:
            if on_delete_error:
                on_delete_error(mid, sid, exc)
            active += 1
            continue
        item.update(
            status="not_found",
            subscription_id=None,
            not_found_at=now,
            search_pending=False,
            error="",
        )
        save(state)
        retired += 1

    return {"retired": retired, "completed": completed, "active": active}


def reopen_not_found(state: dict, *, now: float, cooldown_days: int = 0, force: bool = False) -> int:
    """Reopen retired not_found tracks back to pending when forced or cooldown has elapsed."""
    cooldown = float(cooldown_days or 0)
    if not force and cooldown <= 0:
        return 0
    cooldown_seconds = cooldown * SECONDS_PER_DAY
    reopened = 0
    for item in (state.get("tracks") or {}).values():
        if item.get("status") != "not_found" or item.get("present") is False:
            continue
        if not force:
            not_found_at = item.get("not_found_at")
            if not_found_at is None or (float(now) - float(not_found_at)) < cooldown_seconds:
                continue
        item.update(status="pending", attempts=0, error="", search_pending=False)
        item.pop("retry_at", None)
        item.pop("not_found_at", None)
        item.pop("synced_at", None)
        reopened += 1
    return reopened
