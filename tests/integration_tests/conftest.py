import asyncio
import logging
import os
from collections.abc import AsyncIterator, Callable
from datetime import timedelta
from typing import Any

import pytest

from google.protobuf.duration import from_timedelta
from pytest_docker import Services

from cadence.api.v1.service_domain_pb2 import RegisterDomainRequest
from cadence.client import Client, ClientOptions
from cadence.error import DomainAlreadyExistsError
from cadence.testing import TestServer
from tests.conftest import ENABLE_INTEGRATION_TESTS, KEEP_CADENCE_ALIVE
from tests.integration_tests.helper import CadenceHelper, DOMAIN_NAME


logger = logging.getLogger(__name__)


@pytest.fixture(scope="session")
def docker_compose_file(pytestconfig):
    return os.path.join(
        str(pytestconfig.rootdir), "tests", "integration_tests", "docker-compose.yml"
    )


# Use a consistent project name so it can be reused or replaced by a manually created one
@pytest.fixture(scope="session")
def docker_compose_project_name() -> str:
    return "pytest-cadence"


@pytest.fixture(scope="session")
def docker_cleanup(pytestconfig):
    if pytestconfig.getoption(KEEP_CADENCE_ALIVE):
        return False
    else:
        return ["down -v"]


@pytest.fixture(scope="session")
async def docker_client_options(
    docker_ip: str, docker_services: Services
) -> ClientOptions:
    """Options for the docker Cadence server, once it is up with the test domain."""
    options = ClientOptions(
        domain=DOMAIN_NAME,
        target=f"{docker_ip}:{docker_services.port_for('cadence', 7833)}",
    )
    helper = CadenceHelper(_docker_client(options), "docker_client_options", "")
    async with helper.client() as client:
        logging.info("Connecting to service...")
        # It takes around a minute for the Cadence server to start up with Cassandra
        async with asyncio.timeout(120):
            await client.ready()

        try:
            logging.info("Creating domain %s...", DOMAIN_NAME)
            await client.domain_stub.RegisterDomain(
                RegisterDomainRequest(
                    name=DOMAIN_NAME,
                    workflow_execution_retention_period=from_timedelta(
                        timedelta(days=1)
                    ),
                )
            )
            logging.info("Done creating domain %s", DOMAIN_NAME)
        except DomainAlreadyExistsError:
            logging.info("Domain %s already exists", DOMAIN_NAME)
    return options


@pytest.fixture
async def test_server() -> AsyncIterator[TestServer]:
    async with TestServer() as server:
        yield server


def _docker_client(options: ClientOptions) -> Callable[..., Client]:
    def new_client(**overrides: Any) -> Client:
        return Client(**{**options, **overrides})

    return new_client


@pytest.fixture
def new_client(request: pytest.FixtureRequest) -> Callable[..., Client]:
    if request.config.getoption(ENABLE_INTEGRATION_TESTS):
        options: ClientOptions = request.getfixturevalue("docker_client_options")
        return _docker_client(options)
    server: TestServer = request.getfixturevalue("test_server")
    return server.new_client


# We can't pass around Client objects between tests/fixtures without changing our pytest-asyncio version
# to ensure that they use the same event loop.
# Instead, we can wait for the server to be ready, create the common domain, and then provide a helper capable
# of creating additional clients within each test as needed
@pytest.fixture
async def helper(
    new_client: Callable[..., Client], request: pytest.FixtureRequest
) -> CadenceHelper:
    return CadenceHelper(new_client, request.node.name, request.node.fspath)
