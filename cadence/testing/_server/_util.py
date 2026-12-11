"""Task tokens, protobuf helpers and retry backoff."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from google.protobuf.duration_pb2 import Duration
from google.protobuf.message import Message
from google.protobuf.timestamp_pb2 import Timestamp

from cadence.api.v1.common_pb2 import RetryPolicy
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


def next_retry_backoff(
    policy: RetryPolicy | None,
    attempt: int,
    reason: str,
    now: datetime,
    expiration_time: Timestamp | None,
) -> timedelta | None:
    """Backoff before the next attempt, or None when the policy says stop.

    ``attempt`` is the zero-based attempt that just failed. ``maximum_attempts``
    counts the first attempt, as it does in Cadence.
    """
    if policy is None:
        return None
    initial = duration(policy.initial_interval)
    if initial <= timedelta(0):
        return None
    if policy.maximum_attempts <= 0 and expiration_time is None:
        # Cadence won't retry without some limit.
        return None
    if policy.maximum_attempts > 0 and attempt + 1 >= policy.maximum_attempts:
        return None
    if reason in policy.non_retryable_error_reasons:
        return None
    coefficient = policy.backoff_coefficient or 2.0
    # Float seconds, so a large attempt can't overflow timedelta before the cap.
    try:
        seconds = initial.total_seconds() * coefficient**attempt
    except OverflowError:
        seconds = float("inf")
    maximum = duration(policy.maximum_interval)
    if maximum > timedelta(0):
        seconds = min(seconds, maximum.total_seconds())
    if seconds > timedelta.max.total_seconds():
        return None
    backoff = timedelta(seconds=seconds)
    if expiration_time is not None and now + backoff > expiration_time.ToDatetime(
        tzinfo=timezone.utc
    ):
        return None
    return backoff
