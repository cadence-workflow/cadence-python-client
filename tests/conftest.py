ENABLE_INTEGRATION_TESTS = "--integration-tests"
KEEP_CADENCE_ALIVE = "--keep-cadence-alive"


# Need to define the option in the root conftest.py file
def pytest_addoption(parser):
    parser.addoption(
        ENABLE_INTEGRATION_TESTS,
        action="store_true",
        help="runs the integration tests against a Cadence server in docker-compose instead of the in-memory cadence.testing.TestServer",
    )
    parser.addoption(
        KEEP_CADENCE_ALIVE,
        action="store_true",
        help="skips tearing down the docker-compose project used by the integration tests so it can be reused to quickly iterate on tests",
    )
