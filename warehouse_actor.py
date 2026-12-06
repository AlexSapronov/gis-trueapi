"""Device/operator claims for traceability; these are not authentication credentials."""
from contextvars import ContextVar
from urllib.parse import unquote

from fastapi import Request

current_actor = ContextVar('warehouse_actor',default=None)


async def request_actor(request: Request):
    device=request.headers.get('X-Warehouse-Device','')[:64]
    operator=unquote(request.headers.get('X-Warehouse-Operator',''))[:100]
    token=current_actor.set({'device':device,'operator':operator} if device else None)
    try:
        yield
    finally:
        current_actor.reset(token)
