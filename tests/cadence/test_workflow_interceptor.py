from unittest.mock import Mock

from cadence.client import ClientOptions, _validate_and_copy_defaults
from cadence.workflow import WorkflowInterceptor


def test_client_default_factory_is_identity() -> None:
    options = _validate_and_copy_defaults(
        ClientOptions(domain="domain", target="target")
    )
    next = Mock(spec=WorkflowInterceptor)

    assert options["workflow_interceptor_factory"](next) is next


def test_client_custom_factory_preserved() -> None:
    def factory(next: WorkflowInterceptor) -> WorkflowInterceptor:
        return WorkflowInterceptor(next)

    options = _validate_and_copy_defaults(
        ClientOptions(
            domain="domain", target="target", workflow_interceptor_factory=factory
        )
    )

    assert options["workflow_interceptor_factory"] is factory
