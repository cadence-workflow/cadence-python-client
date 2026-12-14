"""Unit tests for HeartbeatSaver snapshot serialization and checkpointer contract."""

from __future__ import annotations

import pytest

pytest.importorskip("langgraph")

from langchain_core.runnables import RunnableConfig  # noqa: E402
from langgraph.checkpoint.base import empty_checkpoint  # noqa: E402

from cadence.contrib.langgraph._saver import HeartbeatSaver  # noqa: E402


async def test_saver_roundtrip_with_pending_writes() -> None:
    saver = HeartbeatSaver()
    config: RunnableConfig = {"configurable": {"thread_id": "t-1", "checkpoint_ns": ""}}
    cp = empty_checkpoint()
    cp["channel_values"] = {"value": "hello"}

    saved_config = await saver.aput(config, cp, {"source": "loop", "step": 1}, {})
    await saver.aput_writes(
        saved_config,
        writes=[("value", "pending-update"), ("__interrupt__", ("ok?",))],
        task_id="task-1",
        task_path="node",
    )

    exported = saver.export()
    restored = HeartbeatSaver.from_snapshot(exported)

    tup = await restored.aget_tuple(config)
    assert tup is not None
    assert tup.checkpoint["id"] == cp["id"]
    assert tup.checkpoint["channel_values"] == {"value": "hello"}
    assert tup.metadata["step"] == 1
    assert tup.pending_writes == [
        ("task-1", "__interrupt__", ["ok?"]),
        ("task-1", "value", "pending-update"),
    ]

    listed = [item async for item in restored.alist(config)]
    assert len(listed) == 1
    assert listed[0].checkpoint["id"] == cp["id"]


async def test_saver_prunes_previous_checkpoint_writes_on_aput() -> None:
    saver = HeartbeatSaver()
    config: RunnableConfig = {"configurable": {"thread_id": "t-2", "checkpoint_ns": ""}}

    cp1 = empty_checkpoint()
    cp1["id"] = "cp-1"
    cfg1 = await saver.aput(config, cp1, {"source": "loop", "step": 0}, {})
    await saver.aput_writes(cfg1, writes=[("value", "old")], task_id="task-1")

    cp2 = empty_checkpoint()
    cp2["id"] = "cp-2"
    await saver.aput(cfg1, cp2, {"source": "loop", "step": 1}, {})

    tup = await saver.aget_tuple(config)
    assert tup is not None
    assert tup.checkpoint["id"] == "cp-2"
    assert tup.parent_config is not None
    assert tup.parent_config["configurable"]["checkpoint_id"] == "cp-1"
    assert tup.pending_writes == []
    assert await saver.aget_tuple(cfg1) is None
