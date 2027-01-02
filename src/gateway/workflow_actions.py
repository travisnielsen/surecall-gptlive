from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Protocol

import httpx
from azure.communication.callautomation import CommunicationIdentifier, PhoneNumberIdentifier
from azure.core.exceptions import AzureError
from websockets.exceptions import ConnectionClosed

from .call_context import CallContextBackend, CallContextSession
from .call_control import ControlState
from .calls import Call, is_valid_caller_phone
from .live_directives import Directive, OrderContext
from .media import GuardedSend, Playback, PlaybackInterrupted
from .native_checkpoint import ObservationInterpreter
from .observation_state import ObservationDisposition
from .spoken_evidence import TRANSFER_ANNOUNCEMENT
from .workflow import WorkflowPhase, WorkflowSnapshot
from .workflow_runtime import TERMINAL_PROMPTS, WorkflowRuntime

logger = logging.getLogger("gateway")

_INTERRUPTED_CLOSE_QUIET_SECONDS = 5.0
_SPOKEN_CLOSE_QUIET_SECONDS = 1.5


def _min_voiced_ms(prompt: str) -> float:
    # A conservative floor on voiced audio, well under natural speech at any usual pace.
    return 30.0 * len(prompt)


class ProviderActions(Protocol):
    async def hang_up(self, connection_id: str) -> None: ...

    async def submit_transfer(
        self, connection_id: str, target: CommunicationIdentifier, operation_context: str
    ) -> None: ...


def create_workflow_runtime(
    call: Call,
    interpreter: ObservationInterpreter,
    backend: CallContextBackend,
    provider: ProviderActions,
    transfer_number: str,
    send: GuardedSend,
    playback: Playback,
    order_context: OrderContext | None = None,
) -> WorkflowRuntime:
    """Compose the call-local driver."""
    context = CallContextSession(call, backend) if call.greeting_outcome == "matched" else None
    actions = WorkflowActions(call, provider, transfer_number, context, playback=playback)
    runtime = WorkflowRuntime(
        call,
        interpreter,
        send,
        on_hazard=actions.hazard,
        on_off_topic_close=actions.off_topic,
        call_context=context,
        on_normal_close=actions.normal_close,
        on_requested_transfer=actions.requested_transfer,
        order_context=order_context,
        farewell_judge=getattr(interpreter, "said_goodbye", None),
        duplicate_verifier=getattr(interpreter, "verify_duplicates", None),
    )
    actions.runtime = runtime
    return runtime


class WorkflowActions:
    """Coordinate workflow-directed provider actions without claiming playback or answer."""

    def __init__(
        self,
        call: Call,
        provider: ProviderActions,
        transfer_number: str,
        context: CallContextSession | None,
        *,
        playback: Playback | None = None,
        announcement_timeout: float = 5,
        provider_timeout: float = 15,
    ) -> None:
        if (
            call.control is None
            or not is_valid_caller_phone(transfer_number)
            or announcement_timeout <= 0
            or provider_timeout <= announcement_timeout
        ):
            raise ValueError("invalid workflow call-control configuration")
        self._call = call
        self._control = call.control
        self._provider = provider
        self._target = PhoneNumberIdentifier(transfer_number)
        self._context = context
        self._playback = playback
        self._announcement_timeout = announcement_timeout
        self._provider_timeout = provider_timeout
        self._failure_lock = asyncio.Lock()
        self.runtime: WorkflowRuntime | None = None

    def _runtime(self) -> WorkflowRuntime:
        if self.runtime is None:
            raise RuntimeError("workflow runtime is unavailable")
        return self.runtime

    async def hazard(self, expected: WorkflowSnapshot) -> None:
        await self._transfer(expected, latch_hazard=True)

    async def requested_transfer(self, expected: WorkflowSnapshot) -> None:
        await self._transfer(expected, latch_hazard=False)

    async def _transfer(self, expected: WorkflowSnapshot, *, latch_hazard: bool) -> None:
        runtime = self._runtime()
        latch: asyncio.Task[None] | None = None
        if latch_hazard and self._context is not None:
            latch = asyncio.create_task(self._context.latch_hazard())

        async def announce() -> None:
            generation = self._playback.generation if self._playback is not None else None
            mark = self._playback.position if self._playback is not None else 0.0
            # Must finish inside the provider timeout that bounds the whole announcement.
            budget = min(2 * self._announcement_timeout, 0.8 * self._provider_timeout)
            try:
                async with asyncio.timeout(budget):
                    await runtime.announce_transfer(expected, timeout=self._announcement_timeout)
                    if self._playback is not None and generation is not None:
                        if runtime.announcement_end_ms is None:
                            raise ValueError("transfer announcement has no output boundary")
                        await self._playback.wait_through(
                            runtime.announcement_end_ms, generation=generation,
                            spoken_after=mark,
                            min_voiced_ms=_min_voiced_ms(TRANSFER_ANNOUNCEMENT),
                        )
            except TimeoutError:
                logger.warning("Transfer announcement was not confirmed; submitting transfer")
            except PlaybackInterrupted:
                logger.warning("Transfer announcement was interrupted; submitting transfer")
            except (
                AzureError,
                httpx.HTTPError,
                ConnectionClosed,
                OSError,
                ValueError,
                RuntimeError,
            ):
                logger.warning("Transfer announcement failed; submitting transfer")

        async def submit(connection: str, operation: str) -> None:
            await self._provider.submit_transfer(connection, self._target, operation)

        try:
            try:
                transfer = asyncio.create_task(
                    self._control.transfer(announce, submit, timeout=self._provider_timeout)
                )
                try:
                    outcome = await asyncio.shield(transfer)
                except asyncio.CancelledError:
                    try:
                        await transfer
                    except (AzureError, httpx.HTTPError, TimeoutError, ValueError, RuntimeError):
                        logger.warning("Transfer action did not complete during teardown")
                    raise
            except (AzureError, httpx.HTTPError, TimeoutError, ValueError, RuntimeError):
                logger.warning("Transfer action did not complete", exc_info=True)
                outcome = self._control.state
            if outcome is ControlState.TRANSFER_FAILED and not self._call.closed.is_set():
                await self._report_transfer_failure()
        finally:
            if latch is not None:
                try:
                    await latch
                except (AzureError, httpx.HTTPError, TimeoutError, ValueError, RuntimeError):
                    logger.exception("Could not latch the backend call hazard")

    async def _report_transfer_failure(self) -> None:
        runtime = self._runtime()

        def allowed() -> bool:
            snapshot = runtime.workflow.snapshot
            return snapshot.disposition is ObservationDisposition.ESCALATE or (
                snapshot.phase is WorkflowPhase.TRANSFERRING
                and snapshot.disposition is ObservationDisposition.CONTINUE
            )

        async with self._failure_lock:
            while self._control.state is ControlState.TRANSFER_FAILED:
                snapshot = runtime.workflow.snapshot
                if (
                    self._call.closed.is_set()
                    or snapshot.disposition is ObservationDisposition.CLOSED
                ):
                    return
                if not allowed():
                    return
                if await self._finish(Directive.TRANSFER_FAILURE, snapshot, allowed):
                    return
                if runtime.workflow.snapshot == snapshot:
                    return

    async def off_topic(self, expected: WorkflowSnapshot) -> bool:
        runtime = self._runtime()
        return await self._finish(
            Directive.CLOSE_OFF_TOPIC,
            expected,
            lambda: (
                runtime.workflow.snapshot.disposition is ObservationDisposition.CLOSE_OFF_TOPIC
                and runtime.terminal_is_current(expected)
            ),
        )

    async def normal_close(self, expected: WorkflowSnapshot) -> bool:
        runtime = self._runtime()
        return await self._finish(
            Directive.NORMAL_GOODBYE,
            expected,
            lambda: (
                runtime.workflow.snapshot.phase is WorkflowPhase.FINISHING
                and runtime.workflow.snapshot.disposition is ObservationDisposition.CONTINUE
                and runtime.terminal_is_current(expected)
            ),
        )

    async def _finish(
        self, directive: Directive, expected: WorkflowSnapshot, allowed: Callable[[], bool]
    ) -> bool:
        action = asyncio.create_task(self._finish_active(directive, expected, allowed))
        try:
            return await asyncio.shield(action)
        except asyncio.CancelledError:
            try:
                await action
            except (
                AzureError,
                httpx.HTTPError,
                TimeoutError,
                ValueError,
                RuntimeError,
                ConnectionClosed,
                OSError,
            ):
                logger.warning("Terminal action did not complete during teardown", exc_info=True)
            raise

    async def _finish_active(
        self, directive: Directive, expected: WorkflowSnapshot, allowed: Callable[[], bool]
    ) -> bool:
        runtime = self._runtime()
        generation = self._playback.generation if self._playback is not None else None
        mark = self._playback.position if self._playback is not None else 0.0
        # A farewell can take longer to speak than one announcement timeout.
        limit = 3 * self._announcement_timeout
        try:
            end_ms: int | None = None
            spoken_already = False
            try:
                async with asyncio.timeout(limit):
                    spoken_already = await runtime.announce_terminal(
                        directive, expected, timeout=limit
                    )
            except TimeoutError:
                logger.warning("Terminal announcement was not confirmed; waiting for its audio")
            else:
                current = runtime.workflow.snapshot
                if (
                    not allowed()
                    or current.phase is not expected.phase
                    or current.disposition is not expected.disposition
                ):
                    return False
                if self._playback is not None and not spoken_already:
                    end_ms = runtime.terminal_end_ms
                    if end_ms is None:
                        raise ValueError("terminal announcement has no output boundary")
            if spoken_already and self._playback is not None:
                # The farewell began before this check, so wait for its audio to finish.
                async with asyncio.timeout(limit):
                    if not await self._playback.wait_for_quiet(
                        _SPOKEN_CLOSE_QUIET_SECONDS,
                        lambda: allowed() and not self._call.closed.is_set(),
                    ):
                        return False
            elif self._playback is not None and generation is not None:
                # Generated audio can trail its transcript by many seconds.
                await asyncio.wait_for(
                    self._playback.wait_through(
                        end_ms, generation=generation, spoken_after=mark,
                        min_voiced_ms=_min_voiced_ms(TERMINAL_PROMPTS[directive]),
                    ),
                    timeout=limit,
                )
                logger.debug("Terminal playback drain completed: call=%s", self._call.diagnostic_id)
        except TimeoutError:
            logger.warning("Terminal playback drain timed out; checking hangup authorization")
        except PlaybackInterrupted:
            if directive is Directive.TRANSFER_FAILURE:
                logger.warning("Terminal announcement was interrupted; hangup deferred")
                return False
            # A "thanks" over the goodbye brings no new request, so hang up once it is quiet.
            logger.warning("Terminal announcement was interrupted; waiting for quiet")
            assert self._playback is not None
            if not await self._playback.wait_for_quiet(
                _INTERRUPTED_CLOSE_QUIET_SECONDS,
                lambda: allowed() and not self._call.closed.is_set(),
            ):
                return False
        except (ConnectionClosed, OSError):
            logger.warning("Terminal announcement failed; checking hangup authorization")
        except ValueError:
            if not allowed():
                return False
            raise
        if not allowed() or self._call.closed.is_set():
            return False
        try:
            await self._control.hang_up(
                self._provider.hang_up, timeout=self._provider_timeout, allowed=allowed
            )
        except ValueError:
            if not allowed() or self._call.closed.is_set():
                return False
            raise
        logger.info("Hangup submitted: call=%s", self._call.diagnostic_id)
        return True
