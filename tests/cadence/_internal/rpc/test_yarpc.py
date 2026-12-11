import json
from typing import Any

import pytest
from grpc.aio import ClientCallDetails

from cadence._internal.rpc.yarpc import FEATURE_FLAGS_KEY, YarpcMetadataInterceptor
from cadence.api.v1.service_workflow_pb2 import FeatureFlags


async def _sent_feature_flags(feature_flags: FeatureFlags) -> str:
    interceptor = YarpcMetadataInterceptor("cadence-frontend", "test", feature_flags)
    sent: list[ClientCallDetails] = []

    async def continuation(details: ClientCallDetails, request: Any) -> None:
        sent.append(details)

    await interceptor.intercept_unary_unary(
        continuation, ClientCallDetails("/method", None, None, None, None), object()
    )
    metadata = sent[0].metadata
    assert metadata is not None
    values = metadata.get_all(FEATURE_FLAGS_KEY)
    assert len(values) == 1
    assert isinstance(values[0], str)
    return values[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "feature_flags, expected",
    [
        (
            FeatureFlags(),
            {
                "WorkflowExecutionAlreadyCompletedErrorEnabled": False,
                "autoforwardingEnabled": False,
            },
        ),
        (
            FeatureFlags(autoforwarding_enabled=True),
            {
                "WorkflowExecutionAlreadyCompletedErrorEnabled": False,
                "autoforwardingEnabled": True,
            },
        ),
        (
            FeatureFlags(workflow_execution_already_completed_error_enabled=True),
            {
                "WorkflowExecutionAlreadyCompletedErrorEnabled": True,
                "autoforwardingEnabled": False,
            },
        ),
        (
            FeatureFlags(
                workflow_execution_already_completed_error_enabled=True,
                autoforwarding_enabled=True,
            ),
            {
                "WorkflowExecutionAlreadyCompletedErrorEnabled": True,
                "autoforwardingEnabled": True,
            },
        ),
    ],
)
async def test_feature_flags_header_wire_format(
    feature_flags: FeatureFlags, expected: dict[str, bool]
):
    value = await _sent_feature_flags(feature_flags)

    assert "\n" not in value
    assert json.loads(value) == expected
