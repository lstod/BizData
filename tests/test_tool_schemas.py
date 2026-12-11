"""AC-10: no tool takes a caller.

A scope the caller can name is a scope the caller can widen, so no published input schema
has a parameter that could carry a person, a principal or a subject, or, since round 3, a
caller token. Checked on what tools/list publishes, which is what a client sees, and
recursively, so a nested object cannot smuggle one in. Needs no database.
"""

from __future__ import annotations

import inspect
from typing import Any, Iterator

from server.tools import TOOLS

BANNED = ("person", "caller", "principal", "sub", "user", "token")


def property_names(schema: Any) -> Iterator[str]:
    """Every property name anywhere in a JSON schema, including $defs and array items."""
    if isinstance(schema, dict):
        for name, sub_schema in (schema.get("properties") or {}).items():
            yield name
            yield from property_names(sub_schema)
        for key, value in schema.items():
            if key != "properties":
                yield from property_names(value)
    elif isinstance(schema, list):
        for item in schema:
            yield from property_names(item)


def test_published_input_schemas_have_no_caller_parameter(tools):
    """AC-10: no published input schema has a parameter whose name contains person,
    caller, principal, sub, user or token."""
    published = tools.list_tools().tools
    assert {t.name for t in published} == {t.__name__ for t in TOOLS}

    seen: set[str] = set()
    for tool in published:
        names = set(property_names(tool.input_schema))
        seen |= names
        offending = sorted(n for n in names if any(word in n.lower() for word in BANNED))
        assert not offending, f"{tool.name} takes {offending}"

    # Not vacuous: the walk found the parameters the tools are known to take.
    assert {"as_of_date", "engagement_id", "engagement_ids", "run_id", "artifacts"} <= seen


def test_handler_signatures_have_no_caller_parameter():
    """AC-10: the same holds for the handlers the schemas are derived from."""
    for tool in TOOLS:
        params = inspect.signature(tool).parameters
        offending = sorted(n for n in params if any(word in n.lower() for word in BANNED))
        assert not offending, f"{tool.__name__} takes {offending}"
