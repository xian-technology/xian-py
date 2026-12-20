"""Exact indexed predicates for the native event subscription grammar."""

import json
import re
from collections.abc import Mapping
from decimal import Decimal
from typing import TypeAlias

from xian_runtime_types.decimal import ContractingDecimal, canonical_fixed

EventFilters: TypeAlias = Mapping[str, str | int | bool | Decimal | ContractingDecimal]


def _quote(text: str) -> str:
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _name(name: str) -> str:
    if name != "contract" and re.fullmatch(r"[a-zA-Z0-9_]+", name):
        return name
    return _quote(name)


def _text(value: object) -> str:
    if isinstance(value, (Decimal, ContractingDecimal)):
        return canonical_fixed(value)
    if isinstance(value, (str, int)):
        return str(value)
    raise TypeError("expected indexed attribute text, integer, boolean or exact decimal")


def event_fields(contract: str, event: str, filters: EventFilters | None) -> dict[str, str]:
    if not isinstance(contract, str) or not contract.strip():
        raise ValueError("contract must be a nonempty string")
    if filters is None:
        filters = {}
    if not isinstance(filters, Mapping) or len(filters) > 3:
        raise ValueError("filters must map up to three indexed names to values")
    if not all(isinstance(key, str) and key.strip() for key in (event, *filters)):
        raise ValueError("event and field names must be nonempty strings")
    return {key: _text(value) for key, value in filters.items()}


def build_event_query(contract: str, event: str, filters: EventFilters | None = None) -> str:
    fields = event_fields(contract, event, filters)
    event = _name(event)
    predicates = ["xian.event='Tx'", f"{event}.contract={_quote(contract)}"]
    predicates.extend(f"{event}.{_name(key)}={_quote(value)}" for key, value in fields.items())
    query = " AND ".join(predicates)
    # Reserve room for the JSON-RPC envelope in the node's 32 KiB request.
    if len(json.dumps(query)) > 32 * 1024 - 128:
        raise ValueError("event subscription exceeds node request size")
    return query
