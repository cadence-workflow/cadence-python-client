"""Task tokens and protobuf helpers."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from google.protobuf.duration_pb2 import Duration
from google.protobuf.message import Message

from cadence.testing._server import _errors


def encode_token(**fields: Any) -> bytes:
    return json.dumps(fields, sort_keys=True).encode()


def decode_token(token: bytes) -> dict[str, Any]:
    try:
        value = json.loads(token)
    except ValueError:
        raise _errors.bad_request("invalid task token") from None
    if not isinstance(value, dict):
        raise _errors.bad_request("invalid task token")
    return value


def duration(value: Duration) -> timedelta:
    # protobuf has no type stubs for ToTimedelta.
    result: timedelta = value.ToTimedelta()
    return result


def optional(message: Any, name: str) -> Any:
    """The field's value if it is set, else None."""
    return getattr(message, name) if message.HasField(name) else None


def copy_set_fields(dst: Message, src: Message, *names: str) -> None:
    """Copy the message fields in ``names`` that are set on ``src``."""
    for name in names:
        if src.HasField(name):
            getattr(dst, name).CopyFrom(getattr(src, name))
