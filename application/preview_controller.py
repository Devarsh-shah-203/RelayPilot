"""Local mock controller for the Textual UI preview.

This is a disposable preview adapter, not the production runtime. It owns the
request state machine and raw response store, then emits the same typed events
that the real runtime will publish later. It deliberately has no Textual or
Playwright dependency.
"""

from __future__ import annotations

import asyncio
from threading import Event
from time import monotonic
from typing import Callable

from application.contracts import (
    CancelRequest,
    RequestCancelled,
    RequestCompleted,
    RequestFailed,
    RequestStateChanged,
    RequestStatus,
    ResponseDelta,
    ResponseStarted,
    RuntimeEventType,
    SubmitPrompt,
)
from application.request_state import RequestStateMachine
from application.response_store import ResponseStore


class PreviewController:
    """Simulate one request and publish application/runtime events."""

    RESPONSE_TEXT = (
        "This is a simulated RelayPilot response. The full-screen interface "
        "receives updates without rebuilding previous conversation messages.\n\n"
        "## What this preview demonstrates\n\n"
        "- A persistent conversation area.\n"
        "- A multiline composer with an explicit Send button.\n"
        "- A Stop control while a request is active.\n"
        "- A compact status bar and keyboard shortcuts.\n\n"
        "```python\n"
        "def relaypilot_preview() -> str:\n"
        "    return \"UI and browser runtime stay separate.\"\n"
        "```\n\n"
        "The existing browser, memory, workspace, attachment, and edit "
        "implementations have not been changed by this preview."
    )

    def __init__(
        self,
        *,
        response_delay: float = 0.035,
        preparation_delay: float = 0.08,
        submission_delay: float = 0.12,
        response_start_delay: float = 0.55,
    ) -> None:
        self.request_states = RequestStateMachine()
        self.response_store = ResponseStore()
        self.response_delay = max(0.0, response_delay)
        self.preparation_delay = max(0.0, preparation_delay)
        self.submission_delay = max(0.0, submission_delay)
        self.response_start_delay = max(0.0, response_start_delay)
        self._active_request_id: str | None = None
        self._cancel_signals: dict[str, Event] = {}
        self._cancel_requested_before_start: set[str] = set()
        self._known_request_ids: set[str] = set()
        self.last_duration: float | None = None

    @property
    def active_request_id(self) -> str | None:
        return self._active_request_id

    async def submit(
        self,
        command: SubmitPrompt,
        *,
        emit: Callable[[RuntimeEventType], None],
    ) -> None:
        """Run the local preview for a typed submit command."""
        if self._active_request_id is not None:
            raise RuntimeError("A preview request is already active.")

        request_id = command.request_id
        cancel_signal = Event()
        self._active_request_id = request_id
        self._cancel_signals[request_id] = cancel_signal
        if request_id in self._cancel_requested_before_start:
            cancel_signal.set()
            self._cancel_requested_before_start.discard(request_id)
        started_at = monotonic()

        try:
            initial = self.request_states.create(request_id)
            self._known_request_ids.add(request_id)
            emit(RequestStateChanged(
                request_id=request_id,
                previous_status=None,
                status=initial.status,
                message="Preview request queued",
            ))
            self._transition(request_id, RequestStatus.PREPARING, emit)
            await asyncio.sleep(self.preparation_delay)
            if cancel_signal.is_set():
                self._cancel(request_id, emit)
                return

            self._transition(request_id, RequestStatus.SUBMITTING, emit)
            await asyncio.sleep(self.submission_delay)
            if cancel_signal.is_set():
                self._cancel(request_id, emit)
                return

            self._transition(request_id, RequestStatus.SUBMITTED, emit)
            self._transition(request_id, RequestStatus.WAITING_FOR_RESPONSE, emit)

            # Simulate model response-start delay without blocking the event loop.
            await asyncio.sleep(self.response_start_delay)
            if cancel_signal.is_set():
                self._cancel(request_id, emit)
                return

            self._transition(request_id, RequestStatus.STREAMING, emit)
            self.response_store.start(request_id)
            emit(ResponseStarted(request_id=request_id))

            for sequence, chunk in enumerate(
                self._split(self.RESPONSE_TEXT, 9), start=1
            ):
                if cancel_signal.is_set():
                    self._cancel(request_id, emit)
                    return
                self.response_store.append_delta(
                    request_id,
                    sequence=sequence,
                    text=chunk,
                )
                emit(ResponseDelta(
                    request_id=request_id,
                    sequence=sequence,
                    text=chunk,
                ))
                await asyncio.sleep(self.response_delay)

            # Resolve the final cancellation/completion race at the controller.
            if cancel_signal.is_set():
                self._cancel(request_id, emit)
                return

            self.response_store.mark_completed(request_id)
            self._transition(request_id, RequestStatus.COMPLETED, emit)
            self.last_duration = monotonic() - started_at
            emit(RequestCompleted(request_id=request_id))
        except Exception as error:
            try:
                current = self.request_states.get(request_id).status
                if current not in {
                    RequestStatus.COMPLETED,
                    RequestStatus.CANCELLED,
                    RequestStatus.FAILED,
                    RequestStatus.SUBMISSION_UNKNOWN,
                }:
                    self._transition(
                        request_id,
                        RequestStatus.FAILED,
                        emit,
                        message=str(error),
                    )
            except (KeyError, ValueError):
                pass
            emit(RequestFailed(
                request_id=request_id,
                error_code="PREVIEW_ERROR",
                message=str(error),
            ))
        finally:
            if self._active_request_id == request_id:
                self._active_request_id = None
            self._cancel_signals.pop(request_id, None)

    def cancel(self, command: CancelRequest) -> bool:
        """Signal cooperative cancellation for the active preview request."""
        if command.request_id != self._active_request_id:
            # The UI may receive Esc immediately after queuing SubmitPrompt,
            # before this coroutine gets its first event-loop turn. Remember it.
            if self._active_request_id is None:
                if command.request_id in self._known_request_ids:
                    return False
                self._cancel_requested_before_start.add(command.request_id)
                return True
            return False
        signal = self._cancel_signals.get(command.request_id)
        if signal is None:
            self._cancel_requested_before_start.add(command.request_id)
            return True
        signal.set()
        return True

    def get_raw_response(self, request_id: str) -> str:
        """Expose the canonical, unformatted response for preview diagnostics."""
        return self.response_store.get(request_id).raw_content

    def _cancel(
        self,
        request_id: str,
        emit: Callable[[RuntimeEventType], None],
    ) -> None:
        current = self.request_states.get(request_id).status
        if current in {RequestStatus.WAITING_FOR_RESPONSE, RequestStatus.STREAMING}:
            self._transition(request_id, RequestStatus.CANCELLING, emit)
            self._transition(request_id, RequestStatus.CANCELLED, emit)
        elif current in {
            RequestStatus.QUEUED,
            RequestStatus.PREPARING,
            RequestStatus.SUBMITTING,
        }:
            self._transition(request_id, RequestStatus.CANCELLED, emit)
        emit(RequestCancelled(
            request_id=request_id,
            partial_response_preserved=True,
        ))

    def _transition(
        self,
        request_id: str,
        status: RequestStatus,
        emit: Callable[[RuntimeEventType], None],
        *,
        message: str | None = None,
    ) -> None:
        previous = self.request_states.get(request_id).status
        current = self.request_states.transition(
            request_id,
            status,
            message=message,
        )
        emit(RequestStateChanged(
            request_id=request_id,
            previous_status=previous,
            status=current.status,
            message=message,
        ))

    @staticmethod
    def _split(text: str, chunk_size: int) -> list[str]:
        return [text[index:index + chunk_size] for index in range(0, len(text), chunk_size)]
