"""The only module that talks to OpenAI (architecture.md §4): everything else asks it.

Embeddings (Step 3.6), a check of the tool schemas (3.9) and model turns on the Responses
API (4.1): `store=false`, so our database, not OpenAI, holds the conversation (ADR-0006).
The API key is unwrapped here and nowhere else, and provider error text never leaves.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal, Protocol

import openai
from openai import AsyncOpenAI
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from app.config import Settings
from db.models import EMBEDDING_DIMENSIONS

EMBEDDING_BATCH = 64
TIMEOUT_SECONDS = 20.0
MAX_RETRIES = 2
TURN_TIMEOUT_SECONDS = 60.0  # a reasoning model may think for a while before answering
REASONING_ITEMS = ["reasoning.encrypted_content"]


class LLMError(Exception):
    """No usable answer: UNAVAILABLE, RATE_LIMITED, REJECTED or BAD_RESPONSE."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Embedder(Protocol):
    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """One vector per text, in the same order."""


def create_openai_client(settings: Settings) -> AsyncOpenAI:
    return AsyncOpenAI(
        api_key=settings.openai_api_key.get_secret_value(),
        timeout=TIMEOUT_SECONDS,
        max_retries=MAX_RETRIES,
    )


class OpenAIEmbedder:
    def __init__(
        self, client: AsyncOpenAI, model: str, dimensions: int = EMBEDDING_DIMENSIONS
    ) -> None:
        self.client = client
        self.model = model
        self.dimensions = dimensions

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), EMBEDDING_BATCH):
            batch = list(texts[start : start + EMBEDDING_BATCH])
            try:
                response = await self.client.embeddings.create(
                    model=self.model, input=batch, dimensions=self.dimensions
                )
            except openai.RateLimitError:
                raise LLMError("RATE_LIMITED") from None
            except (openai.APIConnectionError, openai.InternalServerError):
                raise LLMError("UNAVAILABLE") from None  # includes timeouts
            except openai.APIError:
                raise LLMError("REJECTED") from None

            # The API says which input each vector belongs to; never trust the list order.
            data = sorted(response.data, key=lambda item: item.index)
            if [item.index for item in data] != list(range(len(batch))) or any(
                len(item.embedding) != self.dimensions for item in data
            ):
                raise LLMError("BAD_RESPONSE")
            vectors.extend(item.embedding for item in data)
        return vectors


@dataclass(frozen=True)
class ToolCheck:
    """OpenAI's own verdict on a set of tool definitions."""

    accepted: bool
    code: str | None = None  # e.g. invalid_function_parameters
    param: str | None = None  # which part was refused, e.g. tools[3].parameters


async def check_tools(client: AsyncOpenAI, model: str, tools: list[dict[str, Any]]) -> ToolCheck:
    """Send the tools in one small request, so the provider's validator judges the schemas.

    A refusal returns the provider's code and the parameter it points at, never its message:
    those two are enough to find the tool, and the message can quote what was sent.
    """
    try:
        await client.responses.create(
            model=model,
            input="Reply with the word OK.",
            tools=tools,
            max_output_tokens=16,
            store=False,
        )
    except (openai.BadRequestError, openai.NotFoundError) as error:
        return ToolCheck(accepted=False, code=error.code, param=error.param)
    except openai.RateLimitError:
        raise LLMError("RATE_LIMITED") from None
    except (openai.APIConnectionError, openai.InternalServerError):
        raise LLMError("UNAVAILABLE") from None
    except openai.APIError:
        raise LLMError("REJECTED") from None
    return ToolCheck(accepted=True)


# --------------------------------------------------------------------------- model turns


@dataclass(frozen=True)
class ModelRequest:
    instructions: str
    input_items: list[dict[str, Any]]  # the whole run so far, replayed every time (store=false)
    tools: list[dict[str, Any]]
    tool_choice: Literal["auto", "none"] = "auto"  # "none": answer now, no more tool calls
    max_output_tokens: int = 4096


class Usage(BaseModel):
    model_config = ConfigDict(frozen=True)

    input_tokens: int = Field(ge=0)
    cached_tokens: int = Field(ge=0)  # part of input_tokens, billed at the cached price
    output_tokens: int = Field(ge=0)
    reasoning_tokens: int = Field(ge=0)  # part of output_tokens


class FunctionCall(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    call_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    arguments: str  # JSON text, parsed and validated by the tool registry


@dataclass(frozen=True)
class ModelTurn:
    response_id: str
    model: str  # the snapshot that answered, e.g. gpt-5-mini-2025-08-07
    output_items: list[dict[str, Any]]  # exactly as returned: stored and replayed verbatim
    function_calls: list[FunctionCall]
    text: str  # the assistant's words in this turn, if any
    usage: Usage
    cost_usd_micros: int | None  # None: no price known for this model (tokens still count)
    incomplete_reason: str | None  # e.g. max_output_tokens; None when the turn completed


class Model(Protocol):
    async def respond(self, request: ModelRequest) -> ModelTurn:
        """One turn: what the model says, or asks to call, next."""


@dataclass(frozen=True)
class Price:
    """USD per million tokens. Times a token count, that is micro-USD."""

    input: Decimal
    cached_input: Decimal
    output: Decimal


# From openai.com/api/pricing at GPT-5's launch (August 2025). Prices change: check them
# before trusting a cost figure, and add the model you use if it is missing.
PRICES = {
    "gpt-5": Price(Decimal("1.25"), Decimal("0.125"), Decimal("10.00")),
    "gpt-5-mini": Price(Decimal("0.25"), Decimal("0.025"), Decimal("2.00")),
    "gpt-5-nano": Price(Decimal("0.05"), Decimal("0.005"), Decimal("0.40")),
}
SNAPSHOT_DATE = re.compile(r"-\d{4}-\d{2}-\d{2}$")


def cost_usd_micros(model: str, usage: Usage) -> int | None:
    price = PRICES.get(model) or PRICES.get(SNAPSHOT_DATE.sub("", model))
    if price is None:
        return None
    cost = (
        (usage.input_tokens - usage.cached_tokens) * price.input
        + usage.cached_tokens * price.cached_input
        + usage.output_tokens * price.output
    )
    return int(cost.to_integral_value(ROUND_HALF_UP))


class _TokenDetails(BaseModel):
    cached_tokens: int = Field(default=0, ge=0)
    reasoning_tokens: int = Field(default=0, ge=0)


class _RawUsage(BaseModel):
    input_tokens: int = Field(ge=0)
    input_tokens_details: _TokenDetails = _TokenDetails()
    output_tokens: int = Field(ge=0)
    output_tokens_details: _TokenDetails = _TokenDetails()


class _Incomplete(BaseModel):
    reason: str | None = None


class _RawResponse(BaseModel):
    """The parts of a response we act on. Everything else is kept, untouched, in `output`."""

    id: str
    model: str
    status: Literal["completed", "incomplete"]
    incomplete_details: _Incomplete | None = None
    output: list[dict[str, Any]]
    usage: _RawUsage


_CALLS = TypeAdapter(list[FunctionCall])


def spoken(part: dict[str, Any]) -> str:
    """What the user may read in a message part: the answer, or the model's refusal."""
    if part.get("type") == "output_text":
        return str(part.get("text", ""))
    if part.get("type") == "refusal":
        return str(part.get("refusal", ""))
    return ""


def parse_turn(content: bytes, *, priced_as: str) -> ModelTurn:
    """A model turn from the raw response body. Anything malformed is BAD_RESPONSE."""
    try:
        raw = _RawResponse.model_validate_json(content)
        calls = _CALLS.validate_python(
            [item for item in raw.output if item.get("type") == "function_call"]
        )
        text = "".join(
            spoken(part)
            for item in raw.output
            if item.get("type") == "message"
            for part in item.get("content", [])
        )
    except (ValidationError, AttributeError):
        raise LLMError("BAD_RESPONSE") from None
    usage = Usage(
        input_tokens=raw.usage.input_tokens,
        cached_tokens=raw.usage.input_tokens_details.cached_tokens,
        output_tokens=raw.usage.output_tokens,
        reasoning_tokens=raw.usage.output_tokens_details.reasoning_tokens,
    )
    return ModelTurn(
        response_id=raw.id,
        model=raw.model,
        output_items=raw.output,
        function_calls=calls,
        text=text,
        usage=usage,
        cost_usd_micros=cost_usd_micros(priced_as, usage),
        incomplete_reason=raw.incomplete_details.reason if raw.incomplete_details else None,
    )


class OpenAIModel:
    def __init__(self, client: AsyncOpenAI, model: str, reasoning_effort: str | None) -> None:
        self.client = client
        self.model = model
        self.reasoning_effort = reasoning_effort

    async def respond(self, request: ModelRequest) -> ModelTurn:
        options: dict[str, Any] = {}
        if request.tools:
            options |= {
                "tools": request.tools,
                "tool_choice": request.tool_choice,
                "parallel_tool_calls": True,
            }
        if self.reasoning_effort is not None:
            # With store=false the encrypted reasoning is the only way the model gets its
            # earlier thinking back on the next turn (architecture.md §6.2).
            options |= {"reasoning": {"effort": self.reasoning_effort}, "include": REASONING_ITEMS}
        try:
            raw = await self.client.responses.with_raw_response.create(
                model=self.model,
                instructions=request.instructions,
                input=request.input_items,  # our own items, replayed verbatim
                max_output_tokens=request.max_output_tokens,
                store=False,
                timeout=TURN_TIMEOUT_SECONDS,
                **options,
            )
        except openai.RateLimitError:
            raise LLMError("RATE_LIMITED") from None
        except (openai.APIConnectionError, openai.InternalServerError):
            raise LLMError("UNAVAILABLE") from None  # includes timeouts, after the SDK's retries
        except openai.APIError:
            raise LLMError("REJECTED") from None
        # The raw body, not the SDK's objects: items are replayed exactly as they came.
        return parse_turn(raw.content, priced_as=self.model)
