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
        if has_active_download and has_active_download(mid, item, sub):
            active += 1
            continue
        delete_subscription(sid)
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
