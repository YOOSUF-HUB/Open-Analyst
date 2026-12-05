"""
Structured-output helpers (decision Q15).

- :func:`strict_json_schema` turns a Pydantic model's JSON Schema into the
  form strict ``json_schema`` mode requires (every property listed in
  ``required``, ``additionalProperties: false``, no ``default`` keywords).
  Optional fields stay optional in meaning: their schema already allows
  ``null``, so the model sends ``null`` instead of omitting them.
- :func:`response_format_for` builds the ``response_format`` request field,
  and :func:`schema_instruction` the system message ``json_object`` mode needs.
- :func:`validate_output` always validates with Pydantic, whatever the mode.
- :func:`repair_messages` builds the single repair turn from validation
  problems.  Problems carry locations and error types only, never input values.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from app.services.llm.base import LLMMessage, StructuredMode

T = TypeVar("T", bound=BaseModel)

MAX_REPORTED_PROBLEMS = 20
MAX_ECHOED_OUTPUT_CHARS = 8_000

_SCHEMA_LIST_KEYS = ("anyOf", "allOf", "oneOf", "prefixItems")
_SCHEMA_MAP_KEYS = ("properties", "$defs", "definitions")


def _strict_node(node: object) -> object:
    if not isinstance(node, Mapping):
        return node
    out: dict[str, object] = {}
    for key, value in node.items():
        if key == "default":
            continue
        if key in _SCHEMA_MAP_KEYS and isinstance(value, Mapping):
            out[key] = {name: _strict_node(sub) for name, sub in value.items()}
        elif key in _SCHEMA_LIST_KEYS and isinstance(value, list):
            out[key] = [_strict_node(sub) for sub in value]
        elif key in ("items", "not", "additionalProperties") and isinstance(value, Mapping):
            out[key] = _strict_node(value)
        else:
            out[key] = value
    properties = out.get("properties")
    if isinstance(properties, Mapping):
        out["required"] = list(properties.keys())
        out["additionalProperties"] = False
    return out


def strict_json_schema(schema: type[BaseModel]) -> dict[str, object]:
    result = _strict_node(schema.model_json_schema())
    assert isinstance(result, dict)
    return result


def schema_name(schema: type[BaseModel]) -> str:
    name = re.sub(r"[^A-Za-z0-9_-]", "_", schema.__name__)[:64]
    return name or "response"


def response_format_for(schema: type[BaseModel], mode: StructuredMode) -> dict[str, object]:
    if mode == "json_schema":
        return {
            "type": "json_schema",
            "json_schema": {
                "name": schema_name(schema),
                "schema": strict_json_schema(schema),
                "strict": True,
            },
        }
    return {"type": "json_object"}


def schema_instruction(schema: type[BaseModel]) -> LLMMessage:
    """System message for ``json_object`` mode, which does not enforce a schema."""
    return LLMMessage(
        role="system",
        content=(
            "Respond with a single JSON object and nothing else. "
            "It must conform to this JSON Schema:\n"
            + json.dumps(strict_json_schema(schema), separators=(",", ":"))
        ),
    )


def format_problems(exc: ValidationError) -> list[str]:
    problems: list[str] = []
    for error in exc.errors(include_url=False, include_input=False, include_context=False):
        loc = ".".join(str(part) for part in error.get("loc", ())) or "<root>"
        problems.append(f"{loc}: {error.get('msg', 'invalid')}")
        if len(problems) >= MAX_REPORTED_PROBLEMS:
            break
    return problems


def validate_output(content: str, schema: type[T]) -> T:
    """Parse and validate model output; raises ``pydantic.ValidationError``."""
    return schema.model_validate_json(content)


def repair_messages(previous_output: str | None, problems: Sequence[str]) -> list[LLMMessage]:
    messages: list[LLMMessage] = []
    if previous_output:
        messages.append(
            LLMMessage(role="assistant", content=previous_output[:MAX_ECHOED_OUTPUT_CHARS])
        )
    listed = (
        "\n".join(f"- {problem}" for problem in problems) or "- the response was not valid JSON"
    )
    messages.append(
        LLMMessage(
            role="user",
            content=(
                "Your previous response did not match the required JSON schema.\n"
                f"Problems:\n{listed}\n"
                "Respond again with only a corrected JSON object that matches the schema."
            ),
        )
    )
    return messages
