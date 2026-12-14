"""Heartbeat-backed LangGraph checkpointer."""

from __future__ import annotations

import base64
import zlib
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import dataclass
from typing import Any, NoReturn

import msgspec
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    WRITES_IDX_MAP,
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    SerializerProtocol,
    get_checkpoint_id,
    get_checkpoint_metadata,
)

from cadence import activity
from cadence.contrib.langgraph._types import HeartbeatProgress

_SNAPSHOT_VERSION = 1

_WriteEntry = tuple[str, str, tuple[str, bytes], str]


@dataclass
class _StoredCheckpoint:
    checkpoint_id: str
    checkpoint: tuple[str, bytes]
    metadata: tuple[str, bytes]
    parent_checkpoint_id: str | None


class HeartbeatSaver(BaseCheckpointSaver[int]):
    """In-memory checkpointer that heartbeats a full snapshot on each superstep.

    Stores only the latest checkpoint per ``(thread_id, checkpoint_ns)`` along
    with that checkpoint's pending writes. ``aput`` sends a Cadence activity
    heartbeat carrying the exported snapshot and a readable progress record;
    ``aput_writes`` only updates in-memory state so every heartbeat reflects a
    clean superstep boundary.
    """

    def __init__(
        self,
        *,
        serde: SerializerProtocol | None = None,
        heartbeat: bool = False,
    ) -> None:
        super().__init__(serde=serde)
        self._heartbeat = heartbeat
        self._checkpoints: dict[tuple[str, str], _StoredCheckpoint] = {}
        self._writes: dict[
            tuple[str, str, str], dict[tuple[str, int], _WriteEntry]
        ] = {}

    def export(self) -> str:
        """Serialize all stored checkpoints and pending writes to an opaque string."""
        checkpoints_data = [
            [
                thread_id,
                checkpoint_ns,
                entry.checkpoint_id,
                entry.checkpoint[0],
                entry.checkpoint[1],
                entry.metadata[0],
                entry.metadata[1],
                entry.parent_checkpoint_id,
            ]
            for (thread_id, checkpoint_ns), entry in self._checkpoints.items()
        ]
        writes_data = [
            [
                thread_id,
                checkpoint_ns,
                checkpoint_id,
                idx,
                task_id,
                channel,
                val_type,
                val_bytes,
                task_path,
            ]
            for (
                thread_id,
                checkpoint_ns,
                checkpoint_id,
            ), bucket in self._writes.items()
            for (_, idx), (
                task_id,
                channel,
                (val_type, val_bytes),
                task_path,
            ) in bucket.items()
        ]
        raw = msgspec.msgpack.encode(
            {
                "v": _SNAPSHOT_VERSION,
                "checkpoints": checkpoints_data,
                "writes": writes_data,
            }
        )
        compressed = zlib.compress(raw)
        return base64.b64encode(compressed).decode("ascii")

    @classmethod
    def from_snapshot(
        cls,
        snapshot: str | None,
        *,
        serde: SerializerProtocol | None = None,
        heartbeat: bool = False,
    ) -> HeartbeatSaver:
        """Restore a saver from a previously exported snapshot string."""
        saver = cls(serde=serde, heartbeat=heartbeat)
        if not snapshot:
            return saver

        raw = zlib.decompress(base64.b64decode(snapshot))
        data = msgspec.msgpack.decode(raw)
        if not isinstance(data, dict) or data.get("v") != _SNAPSHOT_VERSION:
            raise ValueError(f"Unsupported snapshot version: {data.get('v')!r}")

        for item in data.get("checkpoints", ()):
            (
                thread_id,
                checkpoint_ns,
                checkpoint_id,
                cp_type,
                cp_bytes,
                meta_type,
                meta_bytes,
                parent_checkpoint_id,
            ) = item
            saver._checkpoints[(thread_id, checkpoint_ns)] = _StoredCheckpoint(
                checkpoint_id=checkpoint_id,
                checkpoint=(cp_type, cp_bytes),
                metadata=(meta_type, meta_bytes),
                parent_checkpoint_id=parent_checkpoint_id,
            )

        for item in data.get("writes", ()):
            (
                thread_id,
                checkpoint_ns,
                checkpoint_id,
                idx,
                task_id,
                channel,
                val_type,
                val_bytes,
                task_path,
            ) = item
            bucket = saver._writes.setdefault(
                (thread_id, checkpoint_ns, checkpoint_id), {}
            )
            bucket[(task_id, idx)] = (
                task_id,
                channel,
                (val_type, val_bytes),
                task_path,
            )

        return saver

    def _ordered_writes(
        self, thread_id: str, checkpoint_ns: str, checkpoint_id: str
    ) -> list[_WriteEntry]:
        stored = self._writes.get((thread_id, checkpoint_ns, checkpoint_id), {})
        return [
            stored[key]
            for key in sorted(stored, key=lambda key: (stored[key][3], key[0], key[1]))
        ]

    def _to_tuple(
        self, thread_id: str, checkpoint_ns: str, entry: _StoredCheckpoint
    ) -> CheckpointTuple:
        checkpoint: Checkpoint = self.serde.loads_typed(entry.checkpoint)
        metadata: CheckpointMetadata = self.serde.loads_typed(entry.metadata)
        writes = self._ordered_writes(thread_id, checkpoint_ns, entry.checkpoint_id)
        parent_config: RunnableConfig | None = (
            {
                "configurable": {
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "checkpoint_id": entry.parent_checkpoint_id,
                }
            }
            if entry.parent_checkpoint_id
            else None
        )
        return CheckpointTuple(
            config={
                "configurable": {
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "checkpoint_id": entry.checkpoint_id,
                }
            },
            checkpoint=checkpoint,
            metadata=metadata,
            parent_config=parent_config,
            pending_writes=[
                (task_id, channel, self.serde.loads_typed(typed_val))
                for task_id, channel, typed_val, _ in writes
            ],
        )

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        configurable = config["configurable"]
        thread_id: str = configurable["thread_id"]
        checkpoint_ns: str = configurable.get("checkpoint_ns", "")
        entry = self._checkpoints.get((thread_id, checkpoint_ns))
        if entry is None:
            return None

        requested_id = get_checkpoint_id(config)
        if requested_id is not None and entry.checkpoint_id != requested_id:
            return None

        return self._to_tuple(thread_id, checkpoint_ns, entry)

    def list(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> Iterator[CheckpointTuple]:
        configurable = config.get("configurable", {}) if config else {}
        filter_thread_id: str | None = configurable.get("thread_id")
        filter_ns: str | None = configurable.get("checkpoint_ns")
        filter_cp_id = get_checkpoint_id(config) if config else None
        before_cp_id = get_checkpoint_id(before) if before else None

        remaining = limit
        for (thread_id, checkpoint_ns), entry in self._checkpoints.items():
            if filter_thread_id is not None and thread_id != filter_thread_id:
                continue
            if filter_ns is not None and checkpoint_ns != filter_ns:
                continue
            if filter_cp_id is not None and entry.checkpoint_id != filter_cp_id:
                continue
            if before_cp_id is not None and entry.checkpoint_id >= before_cp_id:
                continue

            tup = self._to_tuple(thread_id, checkpoint_ns, entry)
            if filter and not all(tup.metadata.get(k) == v for k, v in filter.items()):
                continue

            if remaining is not None:
                if remaining <= 0:
                    break
                remaining -= 1

            yield tup

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        del new_versions
        configurable = config["configurable"]
        thread_id: str = configurable["thread_id"]
        checkpoint_ns: str = configurable.get("checkpoint_ns", "")
        checkpoint_id: str = checkpoint["id"]

        old_entry = self._checkpoints.get((thread_id, checkpoint_ns))
        if old_entry is not None and old_entry.checkpoint_id != checkpoint_id:
            self._writes.pop((thread_id, checkpoint_ns, old_entry.checkpoint_id), None)

        self._checkpoints[(thread_id, checkpoint_ns)] = _StoredCheckpoint(
            checkpoint_id=checkpoint_id,
            checkpoint=self.serde.dumps_typed(checkpoint),
            metadata=self.serde.dumps_typed(get_checkpoint_metadata(config, metadata)),
            parent_checkpoint_id=configurable.get("checkpoint_id"),
        )
        return {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": checkpoint_id,
            }
        }

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        configurable = config["configurable"]
        thread_id: str = configurable["thread_id"]
        checkpoint_ns: str = configurable.get("checkpoint_ns", "")
        checkpoint_id: str = configurable["checkpoint_id"]
        outer_key = (thread_id, checkpoint_ns, checkpoint_id)
        bucket = self._writes.setdefault(outer_key, {})

        for idx, (channel, value) in enumerate(writes):
            inner_key = (task_id, WRITES_IDX_MAP.get(channel, idx))
            if inner_key[1] >= 0 and inner_key in bucket:
                continue
            bucket[inner_key] = (
                task_id,
                channel,
                self.serde.dumps_typed(value),
                task_path,
            )

    def delete_thread(self, thread_id: str) -> None:
        for cp_key in [k for k in self._checkpoints if k[0] == thread_id]:
            del self._checkpoints[cp_key]
        for write_key in [k for k in self._writes if k[0] == thread_id]:
            del self._writes[write_key]

    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        return self.get_tuple(config)

    async def alist(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> AsyncIterator[CheckpointTuple]:
        for item in self.list(config, filter=filter, before=before, limit=limit):
            yield item

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        updated = self.put(config, checkpoint, metadata, new_versions)
        if self._heartbeat and activity.in_activity():
            raw_step = metadata.get("step")
            progress = HeartbeatProgress(
                step=raw_step if isinstance(raw_step, int) else None,
                checkpoint_id=checkpoint["id"],
            )
            activity.heartbeat(self.export(), progress)
        return updated

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        self.put_writes(config, writes, task_id, task_path)

    async def adelete_thread(self, thread_id: str) -> None:
        self.delete_thread(thread_id)

    def get_delta_channel_history(
        self, *, config: RunnableConfig, channels: Sequence[str]
    ) -> NoReturn:
        del config, channels
        raise NotImplementedError("DeltaChannel is not supported by HeartbeatSaver")

    async def aget_delta_channel_history(
        self, *, config: RunnableConfig, channels: Sequence[str]
    ) -> NoReturn:
        self.get_delta_channel_history(config=config, channels=channels)
