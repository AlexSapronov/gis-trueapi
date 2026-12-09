"""Pure checks shared by detail mutations and the compact list projection."""
from __future__ import annotations
import json
from datetime import datetime, timezone
from typing import Any
from collections.abc import Callable

def shipment_owner_warning_active(until: str | None = None, *, at: datetime | None = None) -> bool:
    if until is None:
        from app_settings import defaults
        until=defaults()['owner_mismatch_until']
    return bool(until and (at or datetime.now(timezone.utc)) < datetime.fromisoformat(until))


def check_current(doc: dict[str, Any], warning_active: Callable[[str | None], bool] = shipment_owner_warning_active) -> Any:
    result = doc['result']
    return (result is not None and doc['result_version'] == doc['version']
            and (doc.get('shipped_at') or not result.get('owner_mismatch_warnings')
                 or warning_active((result.get('policy') or {}).get('owner_mismatch_until'))))


def locked_splits(rows: list[dict[str, Any]], result: dict[str, Any] | None) -> list[dict[str, Any]]:
    result = result or {}
    checked = {code.get('cis'): code for code in result.get('codes', [])}
    locked = []
    for row in rows:
        if row['state'] != 'done':
            locked.append(row)
            continue
        for item in json.loads(row['expected_codes']):
            identity = item.get('cis', '')
            if len(identity) == 38 and identity.startswith('01') and identity[16:18] == '21':
                identity = identity[2:16] + identity[18:]
            code = checked.get(identity)
            if (not code or code.get('status') == 'EMITTED' or
                    (code.get('status') == 'INTRODUCED' and code.get('quantity') != item.get('quantity'))):
                locked.append({**row, 'state':'introducing'})
                break

    return locked

