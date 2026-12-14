# LangGraph Integration with Cadence

## Durable Graph Execution

This module integrates [LangGraph](https://github.com/langchain-ai/langgraph) with Cadence by running a compiled `StateGraph` inside a Cadence activity and checkpointing each superstep to Cadence via activity heartbeats.

**Recovery guarantee:** If a worker crashes or an activity attempt times out mid-run, Cadence retries the activity and resumes from the latest checkpoint Cadence received in heartbeat details. Work performed after that checkpoint may repeat, so tools with external side effects should be idempotent.

## Supported Subset

- One LangGraph `StateGraph` builder registered by name per graph execution.
- Normal runs to completion, and runs with at most one human-in-the-loop approval (`interrupt()`) per graph execution.
  - Triggering more than one pending interrupt at the same time, or a second interrupt after resuming, raises a non-retryable `UnsupportedInterruptError`.
- `DeltaChannel` is not supported (raises `NotImplementedError`) because `HeartbeatSaver` retains only the latest checkpoint.
- Uses only public LangGraph APIs (`BaseCheckpointSaver`, `interrupt`, `Command(resume=...)`, `durability="sync"`, `aget_state`) and runs LangGraph unmodified inside the activity worker.

## How It Works

```mermaid
sequenceDiagram
    participant Client
    participant WF as LangGraphWorkflow
    participant Act as LangGraphActivities.run_graph
    participant Srv as Cadence Server

    Client->>WF: start_workflow("LangGraphWorkflow", graph_name, input)
    WF->>Act: RunGraphRequest(input)
    loop after every superstep
        Act->>Srv: heartbeat(snapshot, progress)
    end
    Note over Act,Srv: On crash or timeout, retry restores the last heartbeat snapshot
    Act-->>WF: RunGraphResult(interrupt, snapshot)
    Client->>WF: query langgraph_pending_interrupt
    Client->>WF: signal langgraph_resume(answer)
    WF->>Act: RunGraphRequest(snapshot, resume=answer)
    Act-->>WF: RunGraphResult(output)
    WF-->>Client: final state
```

## Installation

Install the optional `langgraph` extra:

```sh
uv sync --extra langgraph
```

## Example: Normal Run and Human-in-the-Loop Approval

### Step 1: Define the Graphs and Register Them (`langgraph_agent.py`)

```python
from typing import Any, TypedDict

import cadence
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from cadence.contrib.langgraph import LangGraphActivities, LangGraphWorkflow


class DraftState(TypedDict):
    topic: str
    draft: str
    approved: Any


def write_draft(state: DraftState) -> dict[str, str]:
    return {"draft": f"Draft about {state['topic']}"}


def publish(state: DraftState) -> dict[str, str]:
    return {"draft": f"Published: {state['draft']}"}


def request_approval(state: DraftState) -> dict[str, Any]:
    decision = interrupt({"prompt": f"Approve draft: {state['draft']}?"})
    return {"approved": decision}


def finalize_with_approval(state: DraftState) -> dict[str, str]:
    status = "published" if state["approved"] else "rejected"
    return {"draft": f"{status}: {state['draft']}"}


# 1. Normal run (no interrupts)
normal_graph = StateGraph(DraftState)
normal_graph.add_node("write_draft", write_draft)
normal_graph.add_node("publish", publish)
normal_graph.add_edge(START, "write_draft")
normal_graph.add_edge("write_draft", "publish")
normal_graph.add_edge("publish", END)

# 2. Approval flow (single interrupt)
approval_graph = StateGraph(DraftState)
approval_graph.add_node("write_draft", write_draft)
approval_graph.add_node("request_approval", request_approval)
approval_graph.add_node("finalize", finalize_with_approval)
approval_graph.add_edge(START, "write_draft")
approval_graph.add_edge("write_draft", "request_approval")
approval_graph.add_edge("request_approval", "finalize")
approval_graph.add_edge("finalize", END)

cadence_registry = cadence.Registry()
cadence_registry.register_activities(
    LangGraphActivities(
        graphs={
            "normal_draft": normal_graph,
            "approval_draft": approval_graph,
        }
    )
)
cadence_registry.workflow(LangGraphWorkflow)
```

### Step 2: Start Cadence Server

```sh
curl https://raw.githubusercontent.com/cadence-workflow/cadence/master/docker/docker-compose.yml | docker compose -f - up -d
```

### Step 3: Run Both Flows (`main.py`)

```python
import asyncio
from datetime import timedelta

import cadence
from cadence.api.v1.history_pb2 import EventFilterType
from cadence.api.v1.service_workflow_pb2 import GetWorkflowExecutionHistoryRequest
from cadence.contrib.pydantic import PydanticDataConverter
from langgraph_agent import cadence_registry


async def wait_for_result(client: cadence.Client, execution):
    response = await client.workflow_stub.GetWorkflowExecutionHistory(
        GetWorkflowExecutionHistoryRequest(
            domain=client.domain,
            workflow_execution=execution,
            wait_for_new_event=True,
            history_event_filter_type=EventFilterType.EVENT_FILTER_TYPE_CLOSE_EVENT,
            skip_archival=True,
        )
    )
    payload = response.history.events[-1].workflow_execution_completed_event_attributes.result
    return client.data_converter.from_data(payload, [dict])[0]


async def main() -> None:
    worker = cadence.worker.Worker(
        cadence.Client(
            domain="default",
            target="localhost:7833",
            data_converter=PydanticDataConverter(),
        ),
        "langgraph-task-list",
        cadence_registry,
    )

    async with worker:
        # Normal run
        normal_exec = await worker.client.start_workflow(
            "LangGraphWorkflow",
            "normal_draft",
            {"topic": "Cadence", "draft": "", "approved": None},
            task_list=worker.task_list,
            execution_start_to_close_timeout=timedelta(minutes=5),
        )
        print("Normal result:", await wait_for_result(worker.client, normal_exec))

        # Approval run
        approval_exec = await worker.client.start_workflow(
            "LangGraphWorkflow",
            "approval_draft",
            {"topic": "LangGraph", "draft": "", "approved": None},
            task_list=worker.task_list,
            execution_start_to_close_timeout=timedelta(minutes=10),
        )

        # Poll the query until the graph pauses for approval
        pending = None
        while pending is None:
            try:
                pending = await worker.client.query_workflow(
                    approval_exec.workflow_id,
                    approval_exec.run_id,
                    "langgraph_pending_interrupt",
                    result_type=dict,
                )
            except Exception:
                pass
            if pending is None:
                await asyncio.sleep(0.2)
        print("Pending approval:", pending["value"])

        # Send the approval signal
        await worker.client.signal_workflow(
            approval_exec.workflow_id,
            approval_exec.run_id,
            "langgraph_resume",
            True,
        )
        print("Approval result:", await wait_for_result(worker.client, approval_exec))


if __name__ == "__main__":
    asyncio.run(main())
```

## Defaults and Constraints

- **No background keep-alive.** Heartbeats are sent after each LangGraph superstep (`aput`), so `heartbeat_timeout` must exceed the longest single superstep (for example, the slowest LLM or tool call). The default is `60s`. Override `activity_options` by subclassing `LangGraphWorkflow`:

  ```python
  from datetime import timedelta
  from cadence.contrib.langgraph import DEFAULT_ACTIVITY_OPTIONS, LangGraphWorkflow


  class LongStepLangGraphWorkflow(LangGraphWorkflow):
      activity_options = {
          **DEFAULT_ACTIVITY_OPTIONS,
          "heartbeat_timeout": timedelta(minutes=5),
      }
  ```

- **Explicit retry policy.** Cadence only retries activities when a `retry_policy` is set. `DEFAULT_ACTIVITY_OPTIONS` sets `maximum_attempts=5` and marks `UnsupportedInterruptError`, `GraphRecursionError`, `InvalidUpdateError`, and `KeyError` as non-retryable.
- **Snapshot size limit.** Each heartbeat sends the compressed snapshot of the latest checkpoint. It is bounded by the Cadence domain's blob size limit (typically ~2 MB); exceeding it causes Cadence to fail the activity attempt.
- **Best-effort heartbeats.** This integration uses the SDK's existing fire-and-forget `activity.heartbeat()`. On crash, recovery starts from the latest checkpoint that Cadence actually received; any work after that checkpoint may re-run.
- **Observability and time travel.** Cadence Web shows one activity per run segment (plus the latest `HeartbeatProgress` step and checkpoint ID while pending), rather than one activity per graph node. Time travel is limited to workflow yield points.
