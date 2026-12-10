"""Spans of an SGP evals generation-unit task carry flat ``sgp_evals_*`` keys on the SGP copy.

Expectations come from the contract with sgp-evaluations: the task is created with
``task_metadata = {"sgp_evals": "generation-unit", "generation_run_id", "row_id", "attempt_idx"}``
and its spans must be findable by ``sgp_evals_generation_run_id``, ``sgp_evals_row_id`` and
``sgp_evals_attempt_idx``.
"""

from __future__ import annotations

import uuid
from typing import Any
from datetime import UTC, datetime, timedelta
from contextlib import ExitStack
from unittest.mock import Mock, AsyncMock, patch

import pytest
from temporalio.worker import HandleSignalInput, StartActivityInput, StartChildWorkflowInput, StartLocalActivityInput

from agentex.types.span import Span
from agentex.types.task import Task
from agentex.types.agent import Agent
from agentex.types.event import Event
from agentex.protocol.acp import RPCMethod, SendEventParams, CreateTaskParams, SendMessageParams
from agentex.lib.core.tracing import sgp_evals, sgp_evals_interceptor as interceptor
from agentex.lib.types.tracing import SGPTracingProcessorConfig
from agentex.lib.core.tracing.trace import Trace, AsyncTrace
from agentex.types.task_message_content import TextContent
from agentex.lib.sdk.fastacp.impl.sync_acp import SyncACP
from agentex.lib.core.clients.temporal.types import ConflictWorkflowPolicy
from agentex.lib.core.temporal.workers.worker import AgentexWorker
from agentex.lib.core.temporal.services.temporal_task_service import TemporalTaskService
from agentex.lib.core.tracing.processors.sgp_tracing_processor import (
    SGPSyncTracingProcessor,
    SGPAsyncTracingProcessor,
    _sgp_metadata,
)
from agentex.lib.core.temporal.activities.adk.tracing_activities import EndSpanParams, TracingActivityName

EVAL_METADATA = {
    "sgp_evals": "generation-unit",
    "generation_run_id": "run-42",
    "row_id": "row-7",
    "attempt_idx": 2,
}
EXPECTED_ATTRS = {
    "sgp_evals_generation_run_id": "run-42",
    "sgp_evals_row_id": "row-7",
    "sgp_evals_attempt_idx": 2,
}


@pytest.fixture(autouse=True)
def _clean_registry():
    sgp_evals.clear()
    with patch.object(sgp_evals, "_capture_enabled", True):
        yield
    sgp_evals.clear()


def _in_workflow(memo: dict[str, Any], workflow_id: str = "task-1") -> ExitStack:
    stack = ExitStack()
    stack.enter_context(
        patch.object(interceptor.workflow, "memo_value", side_effect=lambda key, default=None: memo.get(key, default))
    )
    stack.enter_context(patch.object(interceptor.workflow, "info", return_value=Mock(workflow_id=workflow_id)))
    return stack


async def _run_activity(headers: dict[str, Any], workflow_id: str) -> None:
    inbound_next = Mock()
    inbound_next.execute_activity = AsyncMock(return_value="ok")
    with patch.object(interceptor.activity, "info", return_value=Mock(workflow_id=workflow_id)):
        await interceptor._ActivityInbound(inbound_next).execute_activity(Mock(headers=headers))


def _span(trace_id: str = "task-1", task_id: str | None = None, data: Any = None) -> Span:
    return Span(
        id=str(uuid.uuid4()),
        name="s",
        start_time=datetime.now(UTC),
        trace_id=trace_id,
        task_id=task_id,
        data=data,
    )


def _agent() -> Agent:
    return Agent(
        id="a1",
        name="a",
        description="a",
        acp_type="async",
        created_at="2023-01-01T00:00:00Z",
        updated_at="2023-01-01T00:00:00Z",
    )


class TestAttrsFromTaskMetadata:
    def test_eval_task_yields_flat_keys(self) -> None:
        assert sgp_evals.span_attrs_from_task_metadata(EVAL_METADATA) == EXPECTED_ATTRS

    @pytest.mark.parametrize("metadata", [None, {}, {"generation_run_id": "run-42"}, {"other": 1}, "x"])
    def test_non_eval_task_yields_nothing(self, metadata: Any) -> None:
        assert sgp_evals.span_attrs_from_task_metadata(metadata) is None


class TestSGPMetadata:
    def test_registered_task_stamps_sgp_copy_not_span_data(self) -> None:
        sgp_evals.register_task_metadata("task-1", EVAL_METADATA)
        span = _span(data={"caller": "kept"})

        metadata = _sgp_metadata(span)

        assert metadata == {"caller": "kept", **EXPECTED_ATTRS}
        assert span.data == {"caller": "kept"}

    def test_matches_on_span_task_id_when_trace_id_differs(self) -> None:
        sgp_evals.register_task_metadata("task-1", EVAL_METADATA)
        assert _sgp_metadata(_span(trace_id="other", task_id="task-1", data={}))["sgp_evals_row_id"] == "row-7"

    def test_other_tasks_and_non_eval_tasks_are_untouched(self) -> None:
        sgp_evals.register_task_metadata("task-1", EVAL_METADATA)
        sgp_evals.register_task_metadata("task-2", {"unrelated": True})
        assert _sgp_metadata(_span(trace_id="task-2", data={"k": 1})) == {"k": 1}
        assert _sgp_metadata(_span(trace_id="task-3", data={"k": 1})) == {"k": 1}

    def test_eval_span_with_list_data_keeps_list_and_gains_the_ids(self) -> None:
        sgp_evals.register_task_metadata("task-1", EVAL_METADATA)
        assert _sgp_metadata(_span(data=[{"a": 1}])) == {**EXPECTED_ATTRS, "data": [{"a": 1}]}

    def test_task_that_stops_being_an_eval_task_stops_being_stamped(self) -> None:
        sgp_evals.register_task_metadata("task-1", EVAL_METADATA)
        sgp_evals.register_task_metadata("task-1", {"team": "x"})
        assert _sgp_metadata(_span(data={"k": 1})) == {"k": 1}

    def test_registry_is_bounded(self) -> None:
        with patch.object(sgp_evals, "_MAX_TASKS", 2):
            for i in range(3):
                sgp_evals.register_task_metadata(f"t{i}", EVAL_METADATA)
        assert sgp_evals.attrs_for_span(_span(trace_id="t0")) == {}
        assert sgp_evals.attrs_for_span(_span(trace_id="t2")) == EXPECTED_ATTRS


class TestQueuedSpans:
    """A span keeps the ids its task had when it started, even if the task id is reused before export."""

    def test_captured_ids_survive_the_task_being_unregistered(self) -> None:
        sgp_evals.register_task_metadata("task-1", EVAL_METADATA)
        span = _span(data={})
        sgp_evals.capture_for_span(span)

        sgp_evals.unregister_task("task-1")

        assert _sgp_metadata(span) == EXPECTED_ATTRS

    def test_captured_ids_survive_a_new_run_taking_the_task_id(self) -> None:
        sgp_evals.register_task_metadata("task-1", EVAL_METADATA)
        span = _span(data={})
        sgp_evals.capture_for_span(span)

        sgp_evals.register_task("task-1", {"sgp_evals_row_id": "row-99"})

        assert _sgp_metadata(span) == EXPECTED_ATTRS

    def test_plain_span_is_not_stamped_by_a_run_registered_after_it_started(self) -> None:
        sgp_evals.register_task_metadata("other", EVAL_METADATA)
        span = _span(trace_id="task-1", data={"k": 1})
        sgp_evals.capture_for_span(span)

        sgp_evals.register_task_metadata("task-1", EVAL_METADATA)

        assert _sgp_metadata(span) == {"k": 1}

    def test_plain_span_started_with_an_empty_registry_is_not_stamped_later(self) -> None:
        span = _span(trace_id="task-1", data={"k": 1})
        sgp_evals.capture_for_span(span)

        sgp_evals.register_task_metadata("task-1", EVAL_METADATA)

        assert _sgp_metadata(span) == {"k": 1}

    async def test_async_processor_keeps_the_capture_when_the_upload_fails(self) -> None:
        sgp_evals.register_task_metadata("task-1", EVAL_METADATA)
        span = _span(data={})
        sgp_evals.capture_for_span(span)
        span.end_time = datetime.now(UTC)
        module = "agentex.lib.core.tracing.processors.sgp_tracing_processor"
        with patch(f"{module}.tracing.init"), patch(f"{module}.EnvironmentVariables"):
            processor = SGPAsyncTracingProcessor(SGPTracingProcessorConfig(sgp_api_key="", sgp_account_id=""))
        client = Mock()
        client.spans.upsert_batch = AsyncMock(side_effect=[RuntimeError("boom"), None])
        with patch.object(processor, "_get_client", return_value=client):
            with pytest.raises(RuntimeError):
                await processor.on_spans_end([span])
            sgp_evals.unregister_task("task-1")
            assert sgp_evals.attrs_for_span(span) == EXPECTED_ATTRS

            await processor.on_spans_end([span])

        assert sgp_evals.attrs_for_span(span) == {}

    def test_release_drops_the_capture(self) -> None:
        sgp_evals.register_task_metadata("task-1", EVAL_METADATA)
        span = _span(data={})
        sgp_evals.capture_for_span(span)
        sgp_evals.release_span(span.id)
        sgp_evals.unregister_task("task-1")

        assert sgp_evals.attrs_for_span(span) == {}

    def test_captures_are_bounded(self) -> None:
        sgp_evals.register_task_metadata("task-1", EVAL_METADATA)
        spans = [_span(data={}) for _ in range(3)]
        with patch.object(sgp_evals, "_MAX_TASKS", 2):
            for span in spans:
                sgp_evals.capture_for_span(span)
        sgp_evals.unregister_task("task-1")

        assert sgp_evals.attrs_for_span(spans[0]) == {}
        assert sgp_evals.attrs_for_span(spans[2]) == EXPECTED_ATTRS

    def test_plain_spans_cannot_evict_an_eval_span_capture(self) -> None:
        sgp_evals.register_task_metadata("task-1", EVAL_METADATA)
        eval_span = _span(data={})
        sgp_evals.capture_for_span(eval_span)
        sgp_evals.unregister_task("task-1")
        with patch.object(sgp_evals, "_MAX_TASKS", 2):
            for _ in range(5):
                sgp_evals.capture_for_span(_span(data={}))

        assert sgp_evals.attrs_for_span(eval_span) == EXPECTED_ATTRS

    def test_sync_trace_start_span_captures_ids(self) -> None:
        sgp_evals.register_task_metadata("task-1", EVAL_METADATA)
        span = Trace(processors=[], client=Mock(), trace_id="task-1").start_span(name="s")

        sgp_evals.unregister_task("task-1")
        span.data = {}

        assert _sgp_metadata(span) == EXPECTED_ATTRS

    async def test_async_trace_start_span_captures_ids(self) -> None:
        sgp_evals.register_task_metadata("task-1", EVAL_METADATA)
        span = await AsyncTrace(processors=[], client=Mock(), trace_id="task-1", span_queue=Mock()).start_span(name="s")

        sgp_evals.unregister_task("task-1")
        span.data = {}

        assert _sgp_metadata(span) == EXPECTED_ATTRS

    def test_sgp_processor_releases_the_capture_when_the_span_ends(self) -> None:
        sgp_evals.register_task_metadata("task-1", EVAL_METADATA)
        span = _span(data={})
        sgp_evals.capture_for_span(span)
        span.end_time = datetime.now(UTC)
        module = "agentex.lib.core.tracing.processors.sgp_tracing_processor"
        with patch(f"{module}.tracing.init"), patch(f"{module}.EnvironmentVariables"):
            processor = SGPSyncTracingProcessor(SGPTracingProcessorConfig(sgp_api_key="", sgp_account_id=""))
        with patch(f"{module}._build_sgp_span", return_value=Mock()):
            processor.on_span_end(span)
        sgp_evals.unregister_task("task-1")

        assert sgp_evals.attrs_for_span(span) == {}

    def test_spans_are_not_pinned_until_an_sgp_processor_exists(self) -> None:
        module = "agentex.lib.core.tracing.processors.sgp_tracing_processor"
        with patch.object(sgp_evals, "_capture_enabled", False):
            Trace(processors=[], client=Mock(), trace_id="task-1").start_span(name="s")
            assert not sgp_evals._plain_spans

            with patch(f"{module}.tracing.init"), patch(f"{module}.EnvironmentVariables"):
                SGPSyncTracingProcessor(SGPTracingProcessorConfig(sgp_api_key="", sgp_account_id=""))
            Trace(processors=[], client=Mock(), trace_id="task-1").start_span(name="s")
            assert len(sgp_evals._plain_spans) == 1

    def test_plain_span_started_before_pinning_is_not_stamped_by_a_later_run(self) -> None:
        with patch.object(sgp_evals, "_capture_enabled", False):
            span = Trace(processors=[], client=Mock(), trace_id="task-1").start_span(name="s")
        span.start_time -= timedelta(seconds=1)
        span.data = {"k": 1}

        sgp_evals.register_task_metadata("task-1", EVAL_METADATA)

        assert _sgp_metadata(span) == {"k": 1}

    def test_eval_span_started_before_pinning_keeps_its_ids_across_re_registration(self) -> None:
        sgp_evals.register_task_metadata("task-1", EVAL_METADATA)
        with patch.object(sgp_evals, "_capture_enabled", False):
            span = Trace(processors=[], client=Mock(), trace_id="task-1").start_span(name="s")
        span.data = {}

        sgp_evals.register_task_metadata("task-1", dict(EVAL_METADATA))

        assert _sgp_metadata(span) == EXPECTED_ATTRS

    def test_unpinned_span_with_a_naive_start_time_is_compared_as_utc(self) -> None:
        sgp_evals.register_task_metadata("task-1", EVAL_METADATA)
        span = _span(data={})
        span.start_time = datetime.now(UTC).replace(tzinfo=None) + timedelta(seconds=1)

        assert _sgp_metadata(span) == EXPECTED_ATTRS

    def test_async_sgp_processor_enables_pinning(self) -> None:
        module = "agentex.lib.core.tracing.processors.sgp_tracing_processor"
        with patch.object(sgp_evals, "_capture_enabled", False):
            with patch(f"{module}.EnvironmentVariables"):
                SGPAsyncTracingProcessor(SGPTracingProcessorConfig(sgp_api_key="", sgp_account_id=""))
            assert sgp_evals._capture_enabled


class TestAcpServer:
    """Sync and async (base) agents: the ACP server sees the task and spans are emitted in-process."""

    async def _dispatch(self, acp: SyncACP, method: RPCMethod, params: Any) -> Any:
        class _Req:
            headers: dict[str, str] = {}

            async def json(self) -> dict[str, Any]:
                return {"jsonrpc": "2.0", "method": method.value, "params": params.model_dump(mode="json"), "id": "1"}

        return await acp._handle_jsonrpc(_Req())  # pyright: ignore[reportArgumentType]

    async def test_task_create_registers_eval_task(self) -> None:
        acp = SyncACP()
        seen: list[Any] = []

        @acp.on_task_create
        async def handler(params: CreateTaskParams) -> None:
            seen.append(_sgp_metadata(_span(trace_id=params.task.id, data={})))

        task = Task(id="task-1", status="RUNNING", task_metadata=EVAL_METADATA)
        await self._dispatch(acp, RPCMethod.TASK_CREATE, CreateTaskParams(agent=_agent(), task=task, params=None))

        assert seen == [EXPECTED_ATTRS]

    async def test_message_send_registers_eval_task(self) -> None:
        acp = SyncACP()
        seen: list[Any] = []

        @acp.on_message_send
        async def handler(params: SendMessageParams) -> Any:
            seen.append(_sgp_metadata(_span(trace_id=params.task.id, data={})))
            return None

        task = Task(id="task-1", status="RUNNING", task_metadata=EVAL_METADATA)
        params = SendMessageParams(
            agent=_agent(), task=task, content=TextContent(author="user", content="hi"), stream=False
        )
        await self._dispatch(acp, RPCMethod.MESSAGE_SEND, params)

        assert seen == [EXPECTED_ATTRS]

    async def test_non_eval_task_is_not_registered(self) -> None:
        acp = SyncACP()

        @acp.on_task_create
        async def handler(params: CreateTaskParams) -> None:
            return None

        task = Task(id="task-1", status="RUNNING", task_metadata={"team": "x"})
        await self._dispatch(acp, RPCMethod.TASK_CREATE, CreateTaskParams(agent=_agent(), task=task, params=None))

        assert sgp_evals.attrs_for_span(_span(trace_id="task-1")) == {}


def _env_vars() -> Mock:
    env_vars = Mock()
    env_vars.WORKFLOW_NAME = "wf"
    env_vars.WORKFLOW_TASK_QUEUE = "q"
    env_vars.WORKFLOW_EXECUTION_TIMEOUT_SECONDS = 0
    return env_vars


class TestTemporal:
    """Temporal agents: attrs ride the workflow memo, then activity headers, into the worker process."""

    async def _submit(self, task_metadata: dict[str, Any] | None) -> dict[str, Any]:
        client = Mock()
        client.start_workflow = AsyncMock(return_value="task-1")
        service = TemporalTaskService(temporal_client=client, env_vars=_env_vars())
        await service.submit_task(agent=_agent(), task=Task(id="task-1", task_metadata=task_metadata), params=None)
        return client.start_workflow.await_args.kwargs

    async def test_eval_task_workflow_starts_with_attrs_in_memo(self) -> None:
        kwargs = await self._submit(EVAL_METADATA)
        assert kwargs["memo"] == {"sgp_evals_span_attrs": EXPECTED_ATTRS}
        assert kwargs["conflict_policy"] == ConflictWorkflowPolicy.USE_EXISTING

    async def test_non_eval_task_workflow_has_no_memo(self) -> None:
        assert "memo" not in await self._submit({"team": "x"})
        assert "memo" not in await self._submit(None)

    async def test_memo_flows_through_activity_headers_to_worker_registry(self) -> None:
        sent: dict[str, Any] = {}
        next_outbound = Mock()
        next_outbound.start_activity = lambda input: sent.update(headers=input.headers)
        outbound = interceptor._WorkflowOutbound(next_outbound)
        start_input = Mock(spec=StartActivityInput, headers={}, activity="work", args=[])

        with _in_workflow({sgp_evals.MEMO_KEY: EXPECTED_ATTRS}):
            outbound.start_activity(start_input)

        await _run_activity(sent["headers"], workflow_id="task-1")

        assert sgp_evals.attrs_for_span(_span(trace_id="task-1")) == EXPECTED_ATTRS

    async def test_plain_activity_does_not_inherit_a_reused_workflow_ids_eval_attrs(self) -> None:
        sgp_evals.register_task("task-1", EXPECTED_ATTRS)
        inbound_next = Mock()
        inbound_next.execute_activity = AsyncMock(return_value="ok")
        with patch.object(interceptor.activity, "info", return_value=Mock(workflow_id="task-1")):
            await interceptor._ActivityInbound(inbound_next).execute_activity(Mock(headers={}))

        assert sgp_evals.attrs_for_span(_span(trace_id="task-1")) == {}

    def test_workflow_without_memo_adds_no_header(self) -> None:
        sent: dict[str, Any] = {}
        next_outbound = Mock()
        next_outbound.start_activity = lambda input: sent.update(headers=input.headers)
        start_input = Mock(spec=StartActivityInput, headers={}, activity="work", args=[])

        with _in_workflow({}):
            interceptor._WorkflowOutbound(next_outbound).start_activity(start_input)

        assert sent["headers"] == {}

    def test_local_activities_get_the_header_too(self) -> None:
        sent: dict[str, Any] = {}
        next_outbound = Mock()
        next_outbound.start_local_activity = lambda input: sent.update(headers=input.headers)
        start_input = Mock(spec=StartLocalActivityInput, headers={}, activity="work", args=[])

        with _in_workflow({sgp_evals.MEMO_KEY: EXPECTED_ATTRS}):
            interceptor._WorkflowOutbound(next_outbound).start_local_activity(start_input)

        assert interceptor.ATTRS_HEADER in sent["headers"]

    async def test_child_workflow_gets_the_attrs_and_task_id_in_its_memo(self) -> None:
        sent: dict[str, Any] = {}
        next_outbound = Mock()
        next_outbound.start_child_workflow = AsyncMock(side_effect=lambda input: sent.update(memo=input.memo))
        start_input = Mock(spec=StartChildWorkflowInput, memo={"caller": "kept"})

        with _in_workflow({sgp_evals.MEMO_KEY: EXPECTED_ATTRS}, workflow_id="task-1"):
            await interceptor._WorkflowOutbound(next_outbound).start_child_workflow(start_input)

        assert sent["memo"] == {
            "caller": "kept",
            sgp_evals.MEMO_KEY: EXPECTED_ATTRS,
            interceptor.TASK_ID_MEMO_KEY: "task-1",
        }

    async def test_non_eval_child_workflow_memo_is_untouched(self) -> None:
        sent: dict[str, Any] = {}
        next_outbound = Mock()
        next_outbound.start_child_workflow = AsyncMock(side_effect=lambda input: sent.update(memo=input.memo))
        start_input = Mock(spec=StartChildWorkflowInput, memo=None)

        with _in_workflow({}):
            await interceptor._WorkflowOutbound(next_outbound).start_child_workflow(start_input)

        assert sent["memo"] is None

    async def test_child_workflow_activity_stamps_spans_of_the_parent_task(self) -> None:
        sent: dict[str, Any] = {}
        next_outbound = Mock()
        next_outbound.start_activity = lambda input: sent.update(headers=input.headers)
        child_memo = {sgp_evals.MEMO_KEY: EXPECTED_ATTRS, interceptor.TASK_ID_MEMO_KEY: "task-1"}

        with _in_workflow(child_memo, workflow_id="child-wf"):
            interceptor._WorkflowOutbound(next_outbound).start_activity(
                Mock(spec=StartActivityInput, headers={}, activity="work", args=[])
            )
        await _run_activity(sent["headers"], workflow_id="child-wf")

        assert sgp_evals.attrs_for_span(_span(trace_id="task-1")) == EXPECTED_ATTRS
        assert sgp_evals.attrs_for_span(_span(trace_id="child-wf")) == {}

    async def test_header_without_task_id_registers_under_the_workflow_id(self) -> None:
        headers = {interceptor.ATTRS_HEADER: interceptor._converter.to_payload(EXPECTED_ATTRS)}

        await _run_activity(headers, workflow_id="task-1")

        assert sgp_evals.attrs_for_span(_span(trace_id="task-1")) == EXPECTED_ATTRS

    async def test_span_started_on_another_worker_keeps_its_ids_at_end(self) -> None:
        span = _span(data={})
        span.start_time -= timedelta(seconds=1)
        headers = {interceptor.ATTRS_HEADER: interceptor._converter.to_payload(EXPECTED_ATTRS)}

        await _run_activity(headers, workflow_id="task-1")

        assert _sgp_metadata(span) == EXPECTED_ATTRS

    def _span_activities(self, memos: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], Any]:
        """Run start-span then end-span through one workflow's outbound, with the memo each saw."""
        import asyncio

        sent: list[dict[str, Any]] = []
        span = _span(data={})

        def start(input: Any) -> Any:
            sent.append(input.headers)
            done: asyncio.Future[Any] = asyncio.get_event_loop().create_future()
            done.set_result(span.model_dump(mode="json"))
            return done

        next_outbound = Mock()
        next_outbound.start_activity = start
        outbound = interceptor._WorkflowOutbound(next_outbound)
        start_memo, end_memo = memos
        with _in_workflow(start_memo):
            handle = outbound.start_activity(Mock(spec=StartActivityInput, headers={}, activity="start-span", args=[]))
        outbound._record_span_start(handle, start_memo.get(sgp_evals.MEMO_KEY) or None)
        end_params = EndSpanParams(trace_id="task-1", span=span)
        with _in_workflow(end_memo):
            outbound.start_activity(Mock(spec=StartActivityInput, headers={}, activity="end-span", args=[end_params]))
        return sent, span

    async def test_span_ending_on_another_worker_keeps_its_start_ids_after_the_memo_changes(self) -> None:
        new_attrs = {**EXPECTED_ATTRS, "sgp_evals_row_id": "row-8"}
        sent, span = self._span_activities([{sgp_evals.MEMO_KEY: EXPECTED_ATTRS}, {sgp_evals.MEMO_KEY: new_attrs}])

        await _run_activity(sent[1], workflow_id="task-1")

        assert _sgp_metadata(span) == EXPECTED_ATTRS
        assert sgp_evals.attrs_for_span(_span(trace_id="task-1")) == new_attrs

    async def test_span_ending_on_another_worker_keeps_its_ids_after_the_marker_is_dropped(self) -> None:
        sent, span = self._span_activities([{sgp_evals.MEMO_KEY: EXPECTED_ATTRS}, {}])

        await _run_activity(sent[1], workflow_id="task-1")

        assert _sgp_metadata(span) == EXPECTED_ATTRS

    async def test_plain_span_ending_on_another_worker_stays_plain_after_the_task_becomes_an_eval(self) -> None:
        sent, span = self._span_activities([{}, {sgp_evals.MEMO_KEY: EXPECTED_ATTRS}])

        await _run_activity(sent[1], workflow_id="task-1")

        assert _sgp_metadata(span) == {}

    def test_plain_workflow_spans_get_no_header(self) -> None:
        sent, _ = self._span_activities([{}, {}])
        assert sent == [{}, {}]

    def test_span_activity_names_match_the_tracing_activities(self) -> None:
        assert interceptor._START_SPAN == TracingActivityName.START_SPAN.value
        assert interceptor._END_SPAN == TracingActivityName.END_SPAN.value

    async def _signal(
        self, task_metadata: Any, memo: dict[str, Any], replaying_old_history: bool = False, as_dict: bool = False
    ) -> Mock:
        task = Task(id="task-1", task_metadata=task_metadata)
        event = Event(id="e1", agent_id="a1", task_id="task-1", sequence_id=1)
        params: Any = SendEventParams(agent=_agent(), task=task, event=event)
        if as_dict:
            params = params.model_dump()
        inbound_next = Mock()
        inbound_next.handle_signal = AsyncMock()
        upsert = Mock()
        with _in_workflow(memo) as stack:
            stack.enter_context(patch.object(interceptor.workflow, "patched", return_value=not replaying_old_history))
            stack.enter_context(patch.object(interceptor.workflow, "upsert_memo", upsert))
            signal = HandleSignalInput(signal="receive_event", args=[params], headers={})
            await interceptor._WorkflowInbound(inbound_next).handle_signal(signal)
        inbound_next.handle_signal.assert_awaited_once()
        return upsert

    async def test_event_with_new_eval_ids_rewrites_the_memo(self) -> None:
        upsert = await self._signal({**EVAL_METADATA, "row_id": "row-8"}, {sgp_evals.MEMO_KEY: EXPECTED_ATTRS})
        upsert.assert_called_once_with({sgp_evals.MEMO_KEY: {**EXPECTED_ATTRS, "sgp_evals_row_id": "row-8"}})

    async def test_event_that_drops_the_eval_marker_removes_the_memo_entry(self) -> None:
        upsert = await self._signal({"team": "x"}, {sgp_evals.MEMO_KEY: EXPECTED_ATTRS}, as_dict=True)
        upsert.assert_called_once_with({sgp_evals.MEMO_KEY: None})

    async def test_event_with_unchanged_ids_leaves_the_memo_alone(self) -> None:
        assert not (await self._signal(EVAL_METADATA, {sgp_evals.MEMO_KEY: EXPECTED_ATTRS})).called
        assert not (await self._signal({"team": "x"}, {})).called

    async def test_history_recorded_before_the_refresh_replays_without_it(self) -> None:
        upsert = await self._signal({"team": "x"}, {sgp_evals.MEMO_KEY: EXPECTED_ATTRS}, replaying_old_history=True)
        assert not upsert.called

    async def test_worker_runs_with_the_interceptor_ahead_of_agent_interceptors(self) -> None:
        agent_interceptor = interceptor.SGPEvalsInterceptor()
        module = "agentex.lib.core.temporal.workers.worker"
        with ExitStack() as stack:
            stack.enter_context(patch(f"{module}.EnvironmentVariables"))
            stack.enter_context(patch(f"{module}.init_sgp_obs"))
            for name in (
                "shutdown_sgp_obs",
                "shutdown_default_span_queue",
                "shutdown_sync_tracing_processors",
                "get_temporal_client",
            ):
                stack.enter_context(patch(f"{module}.{name}", new=AsyncMock()))
            worker_cls = stack.enter_context(patch(f"{module}.Worker"))
            worker_cls.return_value.run = AsyncMock()
            worker = AgentexWorker(task_queue="q", interceptors=[agent_interceptor])
            stack.enter_context(patch.object(worker, "start_health_check_server", new=AsyncMock()))
            stack.enter_context(patch.object(worker, "_register_agent", new=AsyncMock()))
            await worker.run(activities=[], workflow=object)

        interceptors = worker_cls.call_args.kwargs["interceptors"]
        assert isinstance(interceptors[0], interceptor.SGPEvalsInterceptor)
        assert interceptors[1:] == [agent_interceptor]
