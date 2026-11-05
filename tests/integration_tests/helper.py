from collections.abc import Callable
from contextlib import asynccontextmanager
import pathlib
from typing import AsyncGenerator, Unpack, cast

import pytest

from google.protobuf.proto_json import serialize, parse
from msgspec import json
from cadence import Registry
from cadence.api.v1 import history
from cadence.client import ClientOptions, Client
from cadence.worker import WorkerOptions, Worker

DOMAIN_NAME = "test-domain"


def requires_cadence_server(reason: str) -> pytest.MarkDecorator:
    """Skip unless the tests run against the docker Cadence server."""
    return pytest.mark.skipif(
        "not config.getoption('--integration-tests')",
        reason=f"needs a real Cadence server: {reason}",
    )


class CadenceHelper:
    def __init__(
        self, new_client: Callable[..., Client], test_name: str, fspath: str
    ) -> None:
        self._new_client = new_client
        self.test_name = test_name
        self.fspath = fspath

    @asynccontextmanager
    async def worker(
        self, registry: Registry, **kwargs: Unpack[WorkerOptions]
    ) -> AsyncGenerator[Worker, None]:
        async with self.client() as client:
            async with Worker(client, self.test_name, registry, **kwargs) as w:
                yield w

    def load_history(self, path: str) -> history.History:
        file = pathlib.Path(self.fspath).with_name(path)
        with file.open("rb") as fp:
            as_json = json.decode(fp.read())
            return cast(history.History, parse(history.History, as_json))

    # This isn't useful in a test, but it's useful while writing tests.
    def write_history(self, path: str, h: history.History) -> None:
        file = pathlib.Path(self.fspath).with_name(path)
        with file.open("wb") as fp:
            as_json = json.encode(serialize(h, preserving_proto_field_name=True))
            fp.write(as_json)

    def client(self, **overrides: Unpack[ClientOptions]) -> Client:
        return self._new_client(**overrides)
