"""An in-process fake of the Cadence frontend for tests.

Time is virtual and works like the Java SDK test environments:

* Time skipping is locked by default. Virtual time then advances at wall-clock
  rate, so a test can signal or query a workflow before its timers fire.
* It unlocks while any client waits for a workflow to close with a close-event
  history long poll (``GetWorkflowExecutionHistory`` with
  ``wait_for_new_event`` and ``EVENT_FILTER_TYPE_CLOSE_EVENT``), which is how a
  test waits for a result, and while a test is in :meth:`TestServer.sleep`.
  While unlocked, time jumps to the next timer or timeout whenever no decision
  or activity is pending.
* A running activity moves time at wall-clock rate, so an activity that runs
  longer than its ``start_to_close_timeout`` times out.

Decision tasks are dispatched one at a time across all workflows, in the order
they were scheduled. A failed or timed out decision task fails the workflow
instead of being retried, so unreliable workflow code fails the test.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any, Unpack

from cadence.api.v1 import (
    service_domain_pb2_grpc,
    service_worker_pb2_grpc,
    service_workflow_pb2_grpc,
)
from cadence.client import Client, ClientOptions
from cadence.testing._server._backend import Backend
from cadence.testing._server._channel import InMemoryServer
from cadence.testing._server._services import (
    DomainService,
    WorkerService,
    WorkflowService,
)
from cadence.worker import Registry, Worker, WorkerOptions

DEFAULT_DOMAIN = "test-domain"


class TestServer:
    """In-process Cadence server with virtual time.

    Example::

        async with TestServer() as server:
            await server.new_worker("tl", registry)
            client = server.client
            execution = await client.start_workflow(
                "MyWorkflow",
                task_list="tl",
                execution_start_to_close_timeout=timedelta(days=1),
            )
            # Waiting for the close event lets time skip.
            response = await client.workflow_stub.GetWorkflowExecutionHistory(
                GetWorkflowExecutionHistoryRequest(
                    domain=client.domain,
                    workflow_execution=execution,
                    wait_for_new_event=True,
                    history_event_filter_type=EVENT_FILTER_TYPE_CLOSE_EVENT,
                )
            )
    """

    # Prevent pytest from collecting this as a test case.
    __test__ = False

    def __init__(
        self,
        *,
        start_time: datetime | None = None,
        domains: Sequence[str] = (DEFAULT_DOMAIN,),
    ) -> None:
        """
        Args:
            start_time: Initial virtual time. Defaults to now.
            domains: Domains to register up front. Other domains are created the
                first time a request uses them.
        """
        self._backend = Backend(start_time or datetime.now(timezone.utc))
        for domain in domains:
            self._backend.domain(domain)
        self._server = InMemoryServer()
        service_workflow_pb2_grpc.add_WorkflowAPIServicer_to_server(
            WorkflowService(self._backend), self._server
        )
        service_worker_pb2_grpc.add_WorkerAPIServicer_to_server(
            WorkerService(self._backend), self._server
        )
        service_domain_pb2_grpc.add_DomainAPIServicer_to_server(
            DomainService(self._backend), self._server
        )
        self._client = self.new_client()
        # Started by new_worker and stopped by close.
        self._workers: list[Worker] = []

    async def __aenter__(self) -> "TestServer":
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.close()

    async def start(self) -> None:
        self._backend.start()

    async def close(self) -> None:
        # Workers stop before the channel closes, so their polls don't fail.
        while self._workers:
            await self._workers.pop().close()
        await self._client.close()
        await self._backend.stop()

    @property
    def client(self) -> Client:
        """A client for ``DEFAULT_DOMAIN``, closed with the server."""
        return self._client

    async def new_worker(
        self,
        task_list: str,
        registry: Registry,
        *,
        client: Client | None = None,
        **options: Unpack[WorkerOptions],
    ) -> Worker:
        """Start a worker polling ``task_list``. The server stops it on close.

        It uses :attr:`client` unless ``client`` is given, which must then stay
        open until the server closes.
        """
        worker = Worker(client or self._client, task_list, registry, **options)
        await worker.run()
        self._workers.append(worker)
        return worker

    def now(self) -> datetime:
        """The current virtual time."""
        return self._backend.now()

    async def sleep(self, duration: timedelta) -> None:
        """Advance virtual time by ``duration``.

        Time skipping is unlocked meanwhile, so workflows react to every timer
        on the way, and a running activity still moves time at wall-clock rate.
        """
        if duration < timedelta(0):
            raise ValueError(f"duration must not be negative: {duration}")
        await self._backend.sleep(duration)

    def call_at(
        self, when: datetime, callback: Callable[[], Awaitable[None] | None]
    ) -> None:
        """Run ``callback`` once virtual time reaches ``when``.

        Time skipping stops at ``when``. The callback runs on the server's
        scheduler and its exceptions are logged. If it returns an awaitable,
        time skipping waits for that to complete, so a workflow signalled from
        it sees the signal before any later timer fires::

            server.call_at(
                server.now() + timedelta(minutes=30),
                lambda: client.signal_workflow(workflow_id, run_id, "poke"),
            )

        The awaitable must not wait for virtual time to advance, such as a
        workflow result or :meth:`sleep`: time can't skip until it completes.
        """
        self._backend.call_at(when, callback)

    def client_options(self, **overrides: Unpack[ClientOptions]) -> ClientOptions:
        """Options for a :class:`Client` that talks to this server in memory.

        ``domain`` defaults to ``DEFAULT_DOMAIN``.
        """
        options = ClientOptions(
            domain=DEFAULT_DOMAIN,
            channel_factory=self._server.channel,
        )
        options.update(overrides)
        return options

    def new_client(self, **overrides: Unpack[ClientOptions]) -> Client:
        """A new client for this server. The caller closes it."""
        return Client(**self.client_options(**overrides))
