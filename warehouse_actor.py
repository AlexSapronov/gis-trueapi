"""Automatic device traceability. Warehouse employees do not log in."""
from contextvars import ContextVar

from fastapi import Request

current_actor = ContextVar('warehouse_actor',default=None)


async def request_actor(request: Request):
    device=request.headers.get('X-Warehouse-Device','')[:64]
    token=current_actor.set({'device':device} if device else None)
    try:
        yield
    finally:
        current_actor.reset(token)
