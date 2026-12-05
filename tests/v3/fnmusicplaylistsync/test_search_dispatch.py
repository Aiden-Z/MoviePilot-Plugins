"""验证 v2.0.0 专辑订阅立即搜索队列提交契约与持久化顺序。"""
import ast
import time
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_core import core


def plugin_method(chain, events, scheduler_result=True):
    path = Path(__file__).parents[3] / "plugins.v3/fnmusicplaylistsync/__init__.py"
    tree = ast.parse(path.read_text())
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef))
    method = next(node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == "_queue_album_search")
    module = ast.Module(body=[method], type_ignores=[])
    namespace = {
        "SubscribeChain": lambda: chain,
        "time": time,
        "MUSIC_SOURCES": core.MUSIC_SOURCES,
        "add_plugin_once_job": lambda *args, **kwargs: events.append(("wake", args, kwargs)) or scheduler_result,
        "logger": SimpleNamespace(info=lambda _: None, warning=lambda _: None),
    }
    exec(compile(module, str(path), "exec"), namespace)
    return namespace["_queue_album_search"]


def fixture():
    events = []
    active = {
        11: SimpleNamespace(media_source="qqmusic", media_id="album:alb1"),
        12: SimpleNamespace(media_source="netease", media_id="album:alb2"),
        99: SimpleNamespace(media_source="musicbrainz", media_id="mb-other"),
    }

    def enqueue(**kwargs):
        events.append(("enqueue", kwargs))
        return SimpleNamespace(
            created_count=0,
            coalesced_count=len(kwargs["subscription_ids"]),
            batch=SimpleNamespace(batch_id="batch-v2"),
        )

    chain = SimpleNamespace(
        subscription_repository=SimpleNamespace(get=active.get),
        subscription_search_repository=SimpleNamespace(enqueue=enqueue),
        resume_search_queue=lambda: None,
    )
    state = {
        "albums": {
            "a1": {"present": True, "status": "subscribed", "media_source": "qqmusic", "media_id": "album:alb1", "subscription_id": 11},
            "a2": {"present": True, "status": "subscribed", "media_source": "netease", "media_id": "album:alb2", "subscription_id": 12},
            "a3": {"present": True, "status": "subscribed", "media_source": "qqmusic", "media_id": "album:alb3", "subscription_id": 99},
            "a4": {"present": True, "status": "subscribed", "media_source": "qqmusic", "media_id": "album:alb4", "subscription_id": 123},
        }
    }
    plugin = SimpleNamespace(
        _state=state,
        _save=lambda value: events.append(("save", deepcopy(value))),
    )
    return plugin, chain, events


def test_dispatch_promotes_only_owned_album_subscriptions_then_wakes():
    plugin, chain, events = fixture()
    method = plugin_method(chain, events)
    assert method(plugin) == 2
    assert [event[0] for event in events] == ["enqueue", "save", "wake"]
    args = events[0][1]
    assert args["subscription_ids"] == (11, 12)
    assert args["source"] == "manual" and args["priority"] == 100
    assert events[-1][2]["delay_seconds"] == 0
    assert all(not alb["search_pending"] for alb in plugin._state["albums"].values())
    events.clear()
    assert method(plugin) == 0
    assert not any(event[0] in ("enqueue", "wake") for event in events)


def test_enqueue_failure_does_not_mark_pending_album_searches_as_dispatched():
    plugin, chain, events = fixture()

    def fail(**_):
        raise RuntimeError("queue unavailable")

    chain.subscription_search_repository.enqueue = fail
    with pytest.raises(RuntimeError, match="queue unavailable"):
        plugin_method(chain, events)(plugin)
    assert events == []
    assert all("search_requested_at" not in alb for alb in plugin._state["albums"].values())
