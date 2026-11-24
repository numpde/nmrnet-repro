"""Async scientific exchange, deliberately without a worker-retirement claim."""

from tools.container_guard import require_container

require_container()

import asyncio
import json

from nmrnet_provider.native_session import NativeWorkerExited
from nmrnet_provider.worker_protocol import (
    WorkerProtocolError,
    document,
    frame,
    frame_size,
    require_allocation,
    require_seconds,
)


class WorkerReportedFailure(RuntimeError):
    """Safe message with protected worker diagnostic evidence."""

    def __init__(self, diagnostic):
        super().__init__("Scientific worker failed; preserve its private diagnostic and confirm worker retirement")
        self.diagnostic = diagnostic


class WorkerExchangeTimedOut(TimeoutError):
    """This channel's own exchange deadline elapsed, not a foreign timeout."""

    def __init__(self, message, *, send_started):
        super().__init__(message)
        self.send_started = send_started


class WorkerResultRejected(WorkerProtocolError):
    """Retain an unexpected decoded result reply without rendering its contents."""

    def __init__(self, reply):
        super().__init__(
            "Scientific worker returned an incomplete or malformed batch; preserve its private reply and confirm retirement."
        )
        self.diagnostic = json.dumps(reply, ensure_ascii=True, allow_nan=False, sort_keys=True)


class WorkerClient:
    """One serial framed channel; closure never proves stopped scientific work.

    The caller owns startup, the admitted native operation and confirmed child/scratch retirement.
    Geometry reading and conformer generation share these byte/time bounds and retained close
    observation. Their subclasses own operation-specific state and reply admission.
    """

    def __init__(self, reader, writer, *, allocation, operation_seconds, native=None):
        require_allocation(allocation)
        require_seconds(operation_seconds)
        self._reader, self._writer = reader, writer
        self._allocation = allocation
        self._seconds = operation_seconds
        self._native = native
        self._busy = False
        self._closed = False
        self._close_waiter = None

    async def _exchange(self, request):
        if self._closed or self._busy:
            raise ValueError("Scientific connection is closed or busy; it cannot accept new work")
        self._busy = True
        budget = None
        interruption = None
        send_started = False
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self._seconds
            budget = asyncio.timeout_at(deadline)
            async with budget:
                try:
                    encoded = frame(request | {"allocation": self._allocation})
                    if loop.time() >= deadline:
                        raise WorkerExchangeTimedOut("Scientific exchange deadline elapsed before dispatch", send_started=False)
                    send_started = True
                    self._writer.write(encoded)
                    await self._writer.drain()
                    size = frame_size(await self._reader.readexactly(4))
                    reply = document(await self._reader.readexactly(size))
                    if loop.time() >= deadline:
                        raise WorkerExchangeTimedOut("Scientific reply arrived after its exchange deadline", send_started=True)
                    if self._closed:
                        raise WorkerProtocolError("Scientific connection closed before the reply could be accepted")
                    if reply.get("allocation") != self._allocation:
                        raise WorkerProtocolError("Scientific reply belongs to another worker allocation")
                    if reply.get("kind") == "failure":
                        if set(reply) != {"kind", "allocation", "diagnostic"} or type(reply["diagnostic"]) is not str:
                            raise WorkerProtocolError("Scientific failure reply has no valid diagnostic")
                        raise WorkerReportedFailure(reply["diagnostic"])
                    return reply
                except asyncio.CancelledError as cause:
                    # Only this cancellation can be converted by our timeout
                    # manager; a dependency's replacement error stays foreign.
                    interruption = cause
                    raise
        except TimeoutError as cause:
            timeout = cause
            if interruption is not None and budget.expired() and cause.__cause__ is interruption:
                timeout = WorkerExchangeTimedOut(
                    "Scientific exchange exceeded its configured deadline; its response is unconfirmed.",
                    send_started=send_started,
                )
                timeout.__cause__ = cause
            try:
                self.close()
            except Exception as cleanup:
                raise ExceptionGroup("Scientific exchange timed out and channel close failed", (timeout, cleanup)) from None
            if timeout is cause:
                raise
            raise timeout from cause
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError) as cause:
            primary = cause
            try:
                if self._native is not None:
                    await self._native.observe_failure(cause)
            except BaseException as failure:
                primary = failure
                raise
            finally:
                self._close_after_failure(primary)
            raise
        except (Exception, asyncio.CancelledError) as primary:
            self._close_after_failure(primary)
            raise
        finally:
            self._busy = False

    def close(self):
        """Close the local channel only; the host still owns worker retirement."""
        if self._native is not None:
            self._native.mark_interruption()
        self._closed = True
        self._writer.close()

    def _close_after_failure(self, primary):
        # silent-defaults: allow-contract -- A successful geometry operation has no primary cause; otherwise preserve the existing cause before channel cleanup can change exception chaining.
        previous_cause = None if primary is None else primary.__cause__
        # silent-defaults: allow-contract -- Preserve a primary failure's existing context separately from its explicit cause; successful geometry operations have no exception context to retain.
        previous_context = None if primary is None else primary.__context__
        try:
            self.close()
        except Exception as cleanup:
            if type(primary) is NativeWorkerExited:
                primary.retain_cleanup_failure(cleanup)
            elif isinstance(primary, asyncio.CancelledError):
                failures = []
                for failure in (previous_cause, previous_context, cleanup):
                    if failure is not None and failure is not primary and all(failure is not item for item in failures):
                        failures.append(failure)
                raise primary from BaseExceptionGroup("Scientific exchange interruption and independent close failure", failures)
            elif isinstance(primary, Exception):
                raise ExceptionGroup("Scientific channel failed and its close failed", (primary, cleanup)) from None
            else:
                raise

    async def wait_closed(self):
        """Observe the original local close; caller timeout never cancels it."""
        if not self._closed:
            raise ValueError("Request scientific channel closure before awaiting it.")
        if self._close_waiter is None:
            self._close_waiter = asyncio.create_task(self._writer.wait_closed())
            self._close_waiter.add_done_callback(_observe_close)
        async with asyncio.timeout(self._seconds):
            await asyncio.shield(self._close_waiter)


def _observe_close(task):
    # A cancelled caller must not cause late private stream failures to be logged.
    if not task.cancelled():
        task.exception()
