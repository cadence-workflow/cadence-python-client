from datetime import timedelta
from typing import Any, Callable

from google.protobuf.json_format import MessageToJson
from grpc.aio import Metadata
from grpc.aio import UnaryUnaryClientInterceptor, ClientCallDetails

from cadence.api.v1.service_workflow_pb2 import FeatureFlags


SERVICE_KEY = "rpc-service"
CALLER_KEY = "rpc-caller"
ENCODING_KEY = "rpc-encoding"
ENCODING_PROTO = "proto"
CALLER_TYPE_KEY = "cadence-caller-type"
CALLER_TYPE_VALUE = "sdk"
FEATURE_FLAGS_KEY = "cadence-client-feature-flags"


class YarpcMetadataInterceptor(UnaryUnaryClientInterceptor):
    def __init__(self, service: str, caller: str, feature_flags: FeatureFlags):
        self._metadata = Metadata(
            (SERVICE_KEY, service),
            (CALLER_KEY, caller),
            (ENCODING_KEY, ENCODING_PROTO),
            (CALLER_TYPE_KEY, CALLER_TYPE_VALUE),
            (FEATURE_FLAGS_KEY, _feature_flags_header(feature_flags)),
        )

    async def intercept_unary_unary(
        self,
        continuation: Callable[[ClientCallDetails, Any], Any],
        client_call_details: ClientCallDetails,
        request: Any,
    ) -> Any:
        return await continuation(self._replace_details(client_call_details), request)

    def _replace_details(
        self, client_call_details: ClientCallDetails
    ) -> ClientCallDetails:
        metadata = client_call_details.metadata
        if metadata is None:
            metadata = self._metadata
        else:
            metadata += self._metadata

        return ClientCallDetails(
            method=client_call_details.method,
            timeout=client_call_details.timeout
            or timedelta(seconds=60).total_seconds(),
            metadata=metadata,
            credentials=client_call_details.credentials,
            wait_for_ready=client_call_details.wait_for_ready,
        )


def _feature_flags_header(feature_flags: FeatureFlags) -> str:
    # Same shape as the Java client: compact JSON with every flag present, since
    # gRPC metadata values cannot contain the newlines MessageToJson adds by default.
    header: str = MessageToJson(
        feature_flags, always_print_fields_with_no_presence=True, indent=None
    )
    return header
