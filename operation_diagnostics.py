"""Structured timings with explicit identifiers and no request/response payloads."""
from __future__ import annotations

import functools
import logging
import re
import sys
import time
from uuid import uuid4
from collections.abc import Callable, Coroutine
from contextvars import ContextVar
from typing import Any, ParamSpec, TypeVar

P = ParamSpec('P')
T = TypeVar('T')
operation_id: ContextVar[str] = ContextVar('operation_id', default='-')
LOG = logging.getLogger('gis.operations')


def timed_async(name: str, *, id_arg: int | None = None) -> Callable[[Callable[P, Coroutine[Any, Any, T]]], Callable[P, Coroutine[Any, Any, T]]]:
    def decorate(function: Callable[P, Coroutine[Any, Any, T]]) -> Callable[P, Coroutine[Any, Any, T]]:
        @functools.wraps(function)
        async def measured(*args: P.args, **kwargs: P.kwargs) -> T:
            # Only explicitly selected internal document/job IDs are allowed here.
            identifier = str(args[id_arg]) if id_arg is not None and len(args) > id_arg else operation_id.get()
            if identifier == '-':
                identifier = uuid4().hex
            if identifier != '-' and not re.fullmatch(r'[0-9a-f]{32}|[0-9a-fA-F-]{36}', identifier):
                identifier = '[invalid-id]'
            token = operation_id.set(identifier)
            started = time.perf_counter()
            outcome = 'ok'
            try:
                return await function(*args, **kwargs)
            except BaseException as exc:
                outcome = type(exc).__name__
                raise
            finally:
                LOG.info('operation=%s id=%s outcome=%s duration_ms=%.2f', name,
                         identifier, outcome, (time.perf_counter() - started) * 1000)
                operation_id.reset(token)
        return measured
    return decorate


def safe_failure(logger: logging.Logger, message: str, *identifiers: Any) -> None:
    error = sys.exc_info()[0]
    logger.error(message + ' error_type=%s', *identifiers, error.__name__ if error else 'unknown')
