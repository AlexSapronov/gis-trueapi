"""Bounded local work outside the event loop, with cancellation draining.

Cancellation cannot stop a Python thread. Keep the permit and wait for its
completion before propagating cancellation or cleaning up a document lease.
Writes still MUST check version/revision/check_id inside their transaction.
"""
from __future__ import annotations

import asyncio
import logging
import time
import weakref
from collections.abc import Callable
from functools import partial
from typing import ParamSpec, TypeVar
from operation_diagnostics import operation_id

P = ParamSpec('P')
T = TypeVar('T')
LOG = logging.getLogger('gis.operations')
_limits: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()


async def run_local(function: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    loop = asyncio.get_running_loop()
    limit = _limits.setdefault(loop, asyncio.Semaphore(4))
    queued_at = time.perf_counter()
    async with limit:
        started = time.perf_counter()
        worker = asyncio.create_task(asyncio.to_thread(partial(function, *args, **kwargs)))
        cancelled = False
        outcome = 'ok'
        try:
            while True:
                try:
                    result = await asyncio.shield(worker)
                    break
                except asyncio.CancelledError:
                    cancelled = True
                    if worker.done():
                        # Retrieve any exception, then propagate caller cancellation.
                        worker.result()
                        break
            if cancelled:
                outcome = 'cancelled'
                raise asyncio.CancelledError
            return result
        except BaseException:
            outcome = 'cancelled' if cancelled else 'error'
            raise
        finally:
            # Never include arguments, exception text, tokens, signatures or KMs.
            LOG.info('local operation=%s id=%s outcome=%s queue_ms=%.2f duration_ms=%.2f',
                     getattr(function, '__qualname__', type(function).__name__), operation_id.get(), outcome,
                     (started - queued_at) * 1000, (time.perf_counter() - started) * 1000)
