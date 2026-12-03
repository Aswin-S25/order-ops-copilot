import asyncio
import enum
import json
import re
import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.llm_gateway import Embedder
from app.auth import AuthContext, Scope
from services.carrier import CarrierClient

NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
CODE = re.compile(r"^[A-Z][A-Z0-9_]*$")
MAX_TIMEOUT_SECONDS = 30.0

# Identity comes from the ToolContext only. An argument with one of these names would let
# the model choose whose data it acts on.
IDENTITY_FIELDS = frozenset({"tenant_id", "user_id", "buyer_id", "role", "scopes"})

# OpenAI strict mode accepts only these keywords. Anything else Pydantic emits (title,
# default, minLength, ...) is dropped: Pydantic still enforces it when the call arrives.
KEPT = frozenset(
    {
        "type",
        "description",
        "enum",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "anyOf",
        "minItems",
        "maxItems",
        "pattern",
        "format",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
    }
)

# Shapes strict mode cannot express; refusing them beats sending a schema that lies.
UNSUPPORTED = frozenset(
    {"oneOf", "allOf", "not", "if", "then", "else", "patternProperties", "prefixItems"}
)
FORMATS = frozenset(
    {"date-time", "time", "date", "duration", "email", "hostname", "ipv4", "ipv6", "uuid"}
)


class SideEffect(enum.StrEnum):
    READ = "read"
    WRITE = "write"


def strict_schema(model: type[BaseModel]) -> dict[str, Any]:
    schema = model.model_json_schema()
    definitions = schema.pop("$defs", {})
    return _strict(schema, definitions, seen=())


def _strict(node: dict[str, Any], definitions: dict[str, Any], seen: tuple[str, ...]) -> Any:
    if unsupported := UNSUPPORTED & node.keys():
        raise ValueError(f"strict mode cannot express {sorted(unsupported)}")
    if "$ref" in node:
        name = node["$ref"].removeprefix("#/$defs/")
        if name in seen:
            raise ValueError(f"recursive model {name} cannot be inlined")
        # Keys next to the reference (a field's description) win over the definition's.
        rest = {key: value for key, value in node.items() if key != "$ref"}
        return _strict({**definitions[name], **rest}, definitions, (*seen, name))

    out = {key: value for key, value in node.items() if key in KEPT}
    if "const" in node:
        out["enum"] = [node["const"]]
    if out.get("format") is not None and out["format"] not in FORMATS:
        del out["format"]
    if "anyOf" in out:
        out["anyOf"] = [_strict(branch, definitions, seen) for branch in out["anyOf"]]
    if "items" in out:
        out["items"] = _strict(out["items"], definitions, seen)
    if out.get("type") == "object":
        if node.get("additionalProperties") is not False:
            # The schema would say "no other keys" while Pydantic accepted them.
            raise ValueError("every object model needs model_config extra='forbid'")
        properties = node.get("properties", {})
        out["properties"] = {
            name: _strict(value, definitions, seen) for name, value in properties.items()
        }
        out["required"] = list(properties)
    return out


def field_names(schema: dict[str, Any]) -> set[str]:
    """Every property name at any depth."""
    names: set[str] = set()
    for name, value in schema.get("properties", {}).items():
        names |= {name} | field_names(value)
    for branch in schema.get("anyOf", []):
        names |= field_names(branch)
    if "items" in schema:
        names |= field_names(schema["items"])
    return names


@dataclass(frozen=True)
class ToolContext:
    """Who the tool acts for, from the run's verified principal; never from the model."""

    auth: AuthContext
    sessions: async_sessionmaker[AsyncSession]
    run_id: uuid.UUID
    call_id: str
    now: datetime
    embedder: Embedder
    carrier: CarrierClient


class ToolError(Exception):
    """An expected failure the model should see, e.g. NOT_FOUND or OUTSIDE_RETURN_WINDOW."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        if not CODE.match(code):
            raise ValueError(f"error codes are UPPER_SNAKE_CASE: {code!r}")
        super().__init__(code)
        self.code = code
        self.message = message
        self.retryable = retryable


@dataclass(frozen=True)
class ToolSpec[A: BaseModel, R: BaseModel]:
    name: str
    description: str
    args: type[A]
    fn: Callable[[ToolContext, A], Awaitable[R]]
    scopes: frozenset[Scope]
    side_effect: SideEffect
    timeout_s: float
    requires_approval: bool = False

    def __post_init__(self) -> None:
        if not NAME.match(self.name):
            raise ValueError(f"tool names are lower_snake_case, 1-64 characters: {self.name!r}")
        if not self.description.strip():
            raise ValueError("the description is how the model chooses a tool: write one")
        if not self.scopes:
            raise ValueError("a tool without scopes would be offered to everyone")
        if not 0 < self.timeout_s <= MAX_TIMEOUT_SECONDS:
            raise ValueError(f"timeout_s must be in (0, {MAX_TIMEOUT_SECONDS}]")
        if self.requires_approval and self.side_effect is not SideEffect.WRITE:
            raise ValueError("only a tool that changes something needs approval")
        for name, field in self.args.model_fields.items():
            # Strict mode makes the model send every field, so a default could never apply;
            # an optional field is `X | None = None` and the tool decides what None means.
            if not field.is_required() and field.default is not None:
                raise ValueError(f"{name}: an optional argument defaults to None")
        if identity := field_names(self.parameters) & IDENTITY_FIELDS:
            raise ValueError(f"identity comes from the ToolContext, not arguments: {identity}")

    @property
    def parameters(self) -> dict[str, Any]:
        return strict_schema(self.args)

    def openai_tool(self) -> dict[str, Any]:
        """The Responses API function tool."""
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
            "strict": True,
        }


class ToolResult(BaseModel):
    """What the model reads back: {"ok": true, "result": ...} or {"ok": false, "error": ...}."""

    ok: bool
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None

    @classmethod
    def success(cls, result: BaseModel) -> "ToolResult":
        return cls(ok=True, result=result.model_dump(mode="json"))

    @classmethod
    def failure(cls, code: str, message: str, *, retryable: bool) -> "ToolResult":
        return cls(ok=False, error={"code": code, "message": message, "retryable": retryable})

    def output(self) -> str:
        """The `output` of the function_call_output item."""
        return self.model_dump_json(exclude_none=True)


def invalid_arguments(error: ValidationError) -> ToolResult:
    # Where and what, but never the input: the model's own text is not echoed back.
    problems = "; ".join(
        f"{'.'.join(map(str, item['loc'])) or 'arguments'}: {item['msg']}"
        for item in error.errors()
    )
    return ToolResult.failure("INVALID_ARGUMENTS", problems, retryable=True)


class Registry:
    def __init__(self, specs: Iterable[ToolSpec[Any, Any]]) -> None:
        self.specs: dict[str, ToolSpec[Any, Any]] = {}
        for spec in specs:
            if spec.name in self.specs:
                raise ValueError(f"two tools named {spec.name}")
            self.specs[spec.name] = spec

    def exposed_to(self, auth: AuthContext) -> list[ToolSpec[Any, Any]]:
        """The tools whose every scope the principal holds; the model sees no others."""
        return [spec for spec in self.specs.values() if spec.scopes <= auth.scopes]

    def openai_tools(self, auth: AuthContext) -> list[dict[str, Any]]:
        return [spec.openai_tool() for spec in self.exposed_to(auth)]

    async def call(self, ctx: ToolContext, name: str, arguments: str) -> ToolResult:
        """Run one function_call from the model. Expected failures become results; anything
        else (the database is down) is an infrastructure fault and is raised."""
        spec = self.specs.get(name)
        if spec is None or not spec.scopes <= ctx.auth.scopes:
            # A tool the principal was not offered does not exist for them.
            return ToolResult.failure("UNKNOWN_TOOL", "There is no such tool.", retryable=False)
        try:
            raw = json.loads(arguments)
        except json.JSONDecodeError:
            return ToolResult.failure(
                "INVALID_ARGUMENTS", "The arguments are not valid JSON.", retryable=True
            )
        try:
            args = spec.args.model_validate(raw)  # Pydantic is the real validator
        except ValidationError as error:
            return invalid_arguments(error)
        try:
            async with asyncio.timeout(spec.timeout_s):
                result = await spec.fn(ctx, args)
        except TimeoutError:
            if spec.side_effect is SideEffect.WRITE:
                # It may have happened. A retry would be a new call_id, so a new idempotency
                # key: the model must not simply try again.
                message = "The tool timed out; whether it took effect is unknown."
                return ToolResult.failure("TIMEOUT", message, retryable=False)
            return ToolResult.failure("TIMEOUT", "The tool timed out.", retryable=True)
        except ToolError as error:
            return ToolResult.failure(error.code, error.message, retryable=error.retryable)
        return ToolResult.success(result)
