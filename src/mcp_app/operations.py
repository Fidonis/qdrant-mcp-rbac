"""The declared operations of the catalog entry ``qdrant.collections``.

``operations.json`` holds every tool of this server as the papaia core declares
it for its profile ``rag`` (catalog schema exposes.v1): name, version, effect,
retry class, input and output schema. ``tools/list`` reports exactly these
schemas, and a call is checked against the input schema before it runs, so
what the catalog promises and what the server accepts are the same. A change
of an input schema is a change of the declaration and needs a new operation
``version`` there.

``client_effects`` in the same file is this server's own addition: the effect
each tool needs from the calling client (``r``, ``w``, ``d`` or ``manage``,
see :mod:`mcp_app.client_effects`). Every operation has exactly one, and a
tool checks it before anything else, its input included.
"""
from __future__ import annotations

import copy
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, cast

from fastmcp.exceptions import ToolError
from fastmcp.tools import FunctionTool, ToolResult
from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import best_match
from mcp.types import ToolAnnotations
from pydantic import Field
from pydantic.json_schema import SkipJsonSchema

from .client_effects import CLIENT_EFFECTS, ClientEffect

_DECLARATION = Path(__file__).with_name("operations.json")


@dataclass(frozen=True)
class Operation:
    name: str
    version: int
    effect: str
    retry: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]

    @property
    def annotations(self) -> ToolAnnotations:
        """MCP hints derived from the declared effect and retry class."""
        return ToolAnnotations(
            readOnlyHint=self.effect in ("read", "check"),
            destructiveHint=self.effect == "delete",
            idempotentHint=self.retry in ("safe", "idempotent"),
            openWorldHint=False,
        )


def load_operations(path: Path = _DECLARATION) -> dict[str, Operation]:
    data = json.loads(path.read_text(encoding="utf-8"))
    operations: dict[str, Operation] = {}
    for item in data["operations"]:
        operations[item["name"]] = Operation(
            name=item["name"],
            version=item["version"],
            effect=item["effect"],
            retry=item["retry"],
            input_schema=item["input_schema"],
            output_schema=item["output_schema"],
        )
    return operations


def load_client_effects(path: Path = _DECLARATION) -> dict[str, ClientEffect]:
    """``client_effects`` of the declaration: one known effect per declared operation."""
    data = json.loads(path.read_text(encoding="utf-8"))
    mapping = data.get("client_effects", {})
    names = {item["name"] for item in data["operations"]}
    if set(mapping) != names:
        raise ValueError(
            "client_effects must name every declared operation once: "
            f"missing {sorted(names - set(mapping))}, unknown {sorted(set(mapping) - names)}"
        )
    unknown = {name: e for name, e in mapping.items() if e not in CLIENT_EFFECTS}
    if unknown:
        raise ValueError(f"client_effects with an unknown effect: {unknown}")
    return cast(dict[str, ClientEffect], dict(mapping))


OPERATIONS = load_operations()
CLIENT_EFFECT_OF = load_client_effects()
_VALIDATORS: dict[str, Draft202012Validator] = {}


def _where(path: Any) -> str:
    parts = [str(p) for p in path]
    return ".".join(parts) if parts else "arguments"


class DeclaredTool(FunctionTool):
    """A tool whose input schema is the declared one, enforced before the call.

    Validation messages name the field and the rule only, never the value, so
    no argument (a query, a vector, a payload) ends up in an error or a log line.
    ``client_gate`` runs first: it refuses a calling client that is not released
    for the tool's client effect.
    """

    client_gate: Annotated[
        SkipJsonSchema[Callable[[str], Awaitable[None]] | None], Field(exclude=True)
    ] = None

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        if self.client_gate is not None:
            await self.client_gate(self.name)
        schema = self.parameters
        # A model may send null for an optional field it means to leave out;
        # that is read as left out, never passed on as a value.
        properties = schema.get("properties", {})
        required = set(schema.get("required", []))
        arguments = {
            key: value
            for key, value in arguments.items()
            if not (value is None and key in properties and key not in required)
        }
        cache_key = json.dumps(schema, sort_keys=True)
        validator = _VALIDATORS.get(cache_key)
        if validator is None:
            validator = Draft202012Validator(schema, format_checker=FormatChecker())
            _VALIDATORS[cache_key] = validator
        error = best_match(validator.iter_errors(arguments))
        if error is not None:
            # absolute_path: an error inside anyOf (doc_policy) carries a path
            # relative to the branch it failed in.
            raise ToolError(f"invalid_input: {_where(error.absolute_path)}: {error.validator}")
        return await super().run(arguments)


def declared_tool(
    fn: Callable[..., Any],
    operation: Operation | None = None,
    client_gate: Callable[[str], Awaitable[None]] | None = None,
) -> DeclaredTool:
    """Wrap ``fn`` as the declared operation of the same name."""
    op = operation or OPERATIONS[fn.__name__]
    tool = cast(
        DeclaredTool,
        DeclaredTool.from_function(
            fn,
            name=op.name,
            annotations=op.annotations,
            output_schema=copy.deepcopy(op.output_schema),
        ),
    )
    tool.parameters = copy.deepcopy(op.input_schema)
    tool.client_gate = client_gate
    return tool
