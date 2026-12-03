import csv
import io
import json
from collections.abc import Iterable
from typing import Literal, TypedDict


class Operation(TypedDict):
    kind: Literal["create", "remove"]
    service: str
    credits: int


_FIELDS = ("kind", "service", "credits")
_ALLOWED_OPERATIONS: tuple[Operation, ...] = (
    {"kind": "create", "service": "sandbox-plus", "credits": 12},
    {"kind": "remove", "service": "cache-old", "credits": 0},
)
_INVALID_PLAN = "Invalid mock change plan"


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields: dict[str, object] = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError(_INVALID_PLAN)
        fields[key] = value
    return fields


def parse_plan(data: bytes) -> list[Operation]:
    """Validate the uploaded UTF-8 mock plan and return its operations in canonical order."""
    try:
        plan = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError):
        raise ValueError(_INVALID_PLAN) from None

    if not isinstance(plan, dict) or set(plan) != {"operations"}:
        raise ValueError(_INVALID_PLAN)
    operations = plan["operations"]
    if not isinstance(operations, list) or len(operations) != len(_ALLOWED_OPERATIONS):
        raise ValueError(_INVALID_PLAN)
    if any(
        not isinstance(operation, dict) or type(operation.get("credits")) is not int
        for operation in operations
    ):
        raise ValueError(_INVALID_PLAN)
    if any(allowed not in operations for allowed in _ALLOWED_OPERATIONS):
        raise ValueError(_INVALID_PLAN)

    return [operation.copy() for operation in _ALLOWED_OPERATIONS]


def format_receipt_csv(operations: Iterable[Operation]) -> bytes:
    """Render the persisted create and remove entries as UTF-8 CSV."""
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=_FIELDS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(operations)
    return output.getvalue().encode("utf-8")
