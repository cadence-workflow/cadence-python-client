import asyncio
import inspect
import sys
from typing import Any, Protocol

from cadence import Registry, activity
from cadence._internal.activity._definition import BaseDefinition
from cadence.activity import ActivityDefinition
from tests.cadence.common_activities import (
    Activities,
    ActivityInterface,
    ActivityImpl,
    async_echo,
    async_fn,
    echo,
)


def test_sync_activity_fn() -> None:
    reg = Registry()

    reg.register_activity(echo)

    assert inspect.iscoroutinefunction(echo) is False
    # assert asyncio.iscoroutinefunction(echo) is False
    assert reg.get_activity(echo.name) is not None
    # Verify the decorator doesn't interfere with calling the methods
    assert echo("hello") == "hello"


async def test_async_activity_fn() -> None:
    reg = Registry()

    reg.register_activity(async_fn)

    if sys.version_info >= (3, 12):
        # Python 3.11 will fail the async function check and there is nothing we can do about this.
        assert inspect.iscoroutinefunction(async_fn) is True
    assert asyncio.iscoroutinefunction(async_fn) is True
    assert reg.get_activity(async_fn.name) is not None
    # Verify the decorator doesn't interfere with calling the methods
    await async_fn()


def test_activity_interface() -> None:
    impl = ActivityImpl("expected")
    reg = Registry()

    reg.register_activities(impl)

    assert reg.get_activity(ActivityInterface.add.name) is not None
    assert reg.get_activity(ActivityInterface.do_something.name) is not None
    # Verify the decorator doesn't interfere with calling the methods
    assert impl.add(1, 2) == 3
    assert impl.do_something() == "expected"
    assert ActivityImpl.do_something(impl) == "expected"


def _auto_heartbeat(defn: ActivityDefinition[Any, Any]) -> bool:
    assert isinstance(defn, BaseDefinition)
    return defn.enable_auto_heartbeat


def test_auto_heartbeat_is_disabled_by_default() -> None:
    reg = Registry()

    reg.register_activity(echo)
    reg.register_activity(async_echo)
    reg.register_activities(Activities())

    assert not _auto_heartbeat(reg.get_activity("echo"))
    assert not _auto_heartbeat(reg.get_activity("async_echo"))
    assert not _auto_heartbeat(reg.get_activity("Activities.echo_sync"))
    assert not _auto_heartbeat(reg.get_activity("Activities.echo_async"))


def test_auto_heartbeat_can_be_enabled() -> None:
    reg = Registry()

    @activity.defn(name="defn", enable_auto_heartbeat=True)
    def defn_fn() -> None:
        pass

    @reg.activity(name="sync", enable_auto_heartbeat=True)
    def sync_activity() -> None:
        pass

    @reg.activity(name="async", enable_auto_heartbeat=True)
    async def async_activity() -> None:
        pass

    class AutoHeartbeatActivities:
        @activity.method(name="sync_method", enable_auto_heartbeat=True)
        def sync_method(self) -> None:
            pass

        @activity.method(name="async_method", enable_auto_heartbeat=True)
        async def async_method(self) -> None:
            pass

    reg.register_activity(defn_fn)
    reg.register_activities(AutoHeartbeatActivities())

    for name in ["defn", "sync", "async", "sync_method", "async_method"]:
        assert _auto_heartbeat(reg.get_activity(name)), name


def test_auto_heartbeat_is_kept_by_override() -> None:
    class Interface(Protocol):
        @activity.method(name="run", enable_auto_heartbeat=True)
        def run(self) -> str: ...

    class Impl(Interface):
        @activity.override(Interface.run)
        def run(self) -> str:
            return "done"

    reg = Registry()

    reg.register_activities(Impl())

    assert _auto_heartbeat(reg.get_activity("run"))
    assert Impl().run() == "done"
