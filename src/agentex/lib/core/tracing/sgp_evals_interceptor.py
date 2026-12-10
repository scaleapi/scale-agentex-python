"""Carry an eval task's span attrs from its Temporal workflow memo into the worker's activities.

Spans are emitted by activities in the worker process, which never sees the ACP
server's task. The ACP server puts the attrs in the workflow memo, the outbound
interceptor copies them onto each activity's headers, and the activity
interceptor registers them for the task so the SGP processor can stamp spans.
A child workflow gets the attrs and the task id in its own memo, since it inherits neither.
An event or interrupt signal whose task metadata changed rewrites the memo entry.
Each span's end activity carries the ids it started with, so a memo change only affects new spans.
Non-eval workflows have no memo entry and get no header.
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable, override
from collections import OrderedDict

from temporalio import activity, workflow
from temporalio.worker import (
    Interceptor,
    HandleSignalInput,
    StartActivityInput,
    ExecuteActivityInput,
    StartChildWorkflowInput,
    StartLocalActivityInput,
    ActivityInboundInterceptor,
    WorkflowInboundInterceptor,
    WorkflowOutboundInterceptor,
)
from temporalio.converter import default

from agentex.lib.utils.logging import make_logger
from agentex.lib.core.tracing.sgp_evals import (
    MEMO_KEY,
    pin_span,
    unregister_task,
    register_workflow_task,
    span_attrs_from_task_metadata,
)
from agentex.lib.core.temporal.types.workflow import SignalName

logger = make_logger(__name__)

ATTRS_HEADER = "sgp-evals-span-attrs"
TASK_ID_HEADER = "sgp-evals-task-id"
TASK_ID_MEMO_KEY = "sgp_evals_task_id"
SPAN_ATTRS_HEADER = "sgp-evals-span-start-attrs"
# TracingActivityName values, kept literal so this module does not import the activities and their deps.
_START_SPAN = "start-span"
_END_SPAN = "end-span"
_MAX_OPEN_SPANS = 10_000
# Histories recorded before memo refresh existed replay without the upsert.
MEMO_REFRESH_PATCH = "sgp-evals-memo-refresh"
_TASK_SIGNALS = frozenset({SignalName.RECEIVE_EVENT.value, SignalName.INTERRUPT_TURN.value})
_converter = default().payload_converter


class SGPEvalsInterceptor(Interceptor):
    @override
    def intercept_activity(self, next: ActivityInboundInterceptor) -> ActivityInboundInterceptor:
        return _ActivityInbound(next)

    @override
    def workflow_interceptor_class(self, input: Any) -> type[WorkflowInboundInterceptor] | None:
        return _WorkflowInbound


class _WorkflowInbound(WorkflowInboundInterceptor):
    @override
    def init(self, outbound: WorkflowOutboundInterceptor) -> None:
        super().init(_WorkflowOutbound(outbound))

    @override
    async def handle_signal(self, input: HandleSignalInput) -> None:
        if input.signal in _TASK_SIGNALS:
            _refresh_memo_attrs(input.args)
        return await super().handle_signal(input)


def _memo_attrs() -> dict[str, Any] | None:
    attrs = workflow.memo_value(MEMO_KEY, default=None)
    return attrs if isinstance(attrs, dict) and attrs else None


def _task_id() -> str:
    # The workflow id is the task id (see TemporalTaskService.submit_task), except in a child workflow.
    return workflow.memo_value(TASK_ID_MEMO_KEY, default=None) or workflow.info().workflow_id


def _signal_task(args: Any) -> tuple[Any, Any] | None:
    """The (id, task_metadata) of the task a signal carries, as a model or a dict."""
    params = args[0] if args else None
    task = params.get("task") if isinstance(params, dict) else getattr(params, "task", None)
    if isinstance(task, dict):
        return task.get("id"), task.get("task_metadata")
    return (task.id, task.task_metadata) if task is not None else None


def _refresh_memo_attrs(args: Any) -> None:
    """Point later activities at the ids the task now has, as the ACP server does for its own process."""
    try:
        task = _signal_task(args)
    except Exception:
        logger.warning("failed to read the task from an sgp evals signal", exc_info=True)
        return
    if task is None or task[0] != workflow.info().workflow_id:
        return
    attrs = span_attrs_from_task_metadata(task[1])
    if attrs != _memo_attrs() and workflow.patched(MEMO_REFRESH_PATCH):
        workflow.upsert_memo({MEMO_KEY: attrs})


def _span_id(span: Any) -> str | None:
    span_id = span.get("id") if isinstance(span, dict) else getattr(span, "id", None)
    return span_id if isinstance(span_id, str) else None


def _end_span_id(args: Any) -> str | None:
    params = args[0] if args else None
    return _span_id(params.get("span") if isinstance(params, dict) else getattr(params, "span", None))


class _WorkflowOutbound(WorkflowOutboundInterceptor):
    def __init__(self, next: WorkflowOutboundInterceptor) -> None:
        super().__init__(next)
        # The ids each open span started with, since its end activity may run on a worker that never saw them.
        self._open_spans: OrderedDict[str, dict[str, Any] | None] = OrderedDict()

    def _record_span_start(self, handle: asyncio.Future[Any], attrs: dict[str, Any] | None) -> None:
        if handle.cancelled() or handle.exception() is not None:
            return
        span_id = _span_id(handle.result())
        if span_id:
            self._open_spans[span_id] = attrs
            while len(self._open_spans) > _MAX_OPEN_SPANS:
                self._open_spans.popitem(last=False)

    def _start(
        self,
        input: StartActivityInput | StartLocalActivityInput,
        start: Callable[[Any], workflow.ActivityHandle[Any]],
    ) -> workflow.ActivityHandle[Any]:
        attrs = _memo_attrs()
        headers = dict(input.headers)
        if attrs:
            headers[ATTRS_HEADER] = _converter.to_payload(attrs)
            headers[TASK_ID_HEADER] = _converter.to_payload(_task_id())
        if input.activity == _END_SPAN:
            span_id = _end_span_id(input.args)
            if span_id and span_id in self._open_spans:
                start_attrs = self._open_spans.pop(span_id)
                if start_attrs or attrs:
                    headers[SPAN_ATTRS_HEADER] = _converter.to_payload({"span_id": span_id, "attrs": start_attrs or {}})
        input.headers = headers
        handle = start(input)
        if input.activity == _START_SPAN:
            handle.add_done_callback(lambda done: self._record_span_start(done, attrs))
        return handle

    @override
    def start_activity(self, input: StartActivityInput) -> workflow.ActivityHandle[Any]:
        return self._start(input, super().start_activity)

    @override
    def start_local_activity(self, input: StartLocalActivityInput) -> workflow.ActivityHandle[Any]:
        return self._start(input, super().start_local_activity)

    @override
    async def start_child_workflow(self, input: StartChildWorkflowInput) -> workflow.ChildWorkflowHandle[Any, Any]:
        attrs = _memo_attrs()
        if attrs:
            input.memo = {**(input.memo or {}), MEMO_KEY: attrs, TASK_ID_MEMO_KEY: _task_id()}
        return await super().start_child_workflow(input)


class _ActivityInbound(ActivityInboundInterceptor):
    @override
    async def execute_activity(self, input: ExecuteActivityInput) -> Any:
        payload = input.headers.get(ATTRS_HEADER)
        task_id_payload = input.headers.get(TASK_ID_HEADER)
        # Older workers send no task id header, and outside a child workflow the workflow id is the task id.
        task_id = activity.info().workflow_id
        if task_id and payload is None:
            # A reused workflow id must not inherit a previous eval run's ids.
            unregister_task(task_id)
        elif payload is not None:
            try:
                if task_id_payload is not None:
                    task_id = _converter.from_payload(task_id_payload, str)
                if task_id:
                    register_workflow_task(task_id, _converter.from_payload(payload, dict))
            except Exception:
                logger.warning("failed to read sgp evals span attrs from activity headers", exc_info=True)
        span_payload = input.headers.get(SPAN_ATTRS_HEADER)
        if span_payload is not None:
            try:
                span_start = _converter.from_payload(span_payload, dict)
                pin_span(span_start["span_id"], span_start["attrs"])
            except Exception:
                logger.warning("failed to read sgp evals span start attrs from activity headers", exc_info=True)
        return await super().execute_activity(input)
