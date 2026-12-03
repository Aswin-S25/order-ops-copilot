"""The gateway over a fake transport: embeddings, the tool check and model turns."""

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx2
import pytest
from openai import AsyncOpenAI

from agent.llm_gateway import (
    EMBEDDING_BATCH,
    TURN_TIMEOUT_SECONDS,
    LLMError,
    ModelRequest,
    ModelTurn,
    OpenAIEmbedder,
    OpenAIModel,
    ToolCheck,
    Usage,
    check_tools,
    cost_usd_micros,
    parse_turn,
)
from tests.support import (
    function_call_item,
    message_item,
    reasoning_item,
    response_body,
)

ROOT = Path(__file__).resolve().parents[2]
DIMENSIONS = 4
API_KEY = "sk-test-not-a-real-key"


class Provider:
    """A scripted embeddings endpoint. `reply` builds the response for each request."""

    def __init__(self, reply: Any = None) -> None:
        self.reply = reply or self.vectors
        self.requests: list[httpx2.Request] = []

    @staticmethod
    def vectors(body: dict[str, Any]) -> httpx2.Response:
        data = [
            {"object": "embedding", "index": i, "embedding": [float(len(text))] * DIMENSIONS}
            for i, text in enumerate(body["input"])
        ]
        data.reverse()  # the API may list them in any order
        usage = {"prompt_tokens": 1, "total_tokens": 1}
        return httpx2.Response(
            200, json={"object": "list", "model": body["model"], "data": data, "usage": usage}
        )

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self.reply(json.loads(request.content))

    def embed(self, texts: list[str]) -> list[list[float]]:
        async def run() -> list[list[float]]:
            http = httpx2.AsyncClient(transport=httpx2.MockTransport(self.handle))
            client = AsyncOpenAI(api_key=API_KEY, http_client=http, max_retries=0)
            async with client:
                return await OpenAIEmbedder(client, "test-embedding", DIMENSIONS).embed(texts)

        return asyncio.run(run())


def test_texts_are_sent_in_batches_and_vectors_come_back_in_input_order() -> None:
    texts = [f"text number {i}" + "!" * i for i in range(EMBEDDING_BATCH + 6)]
    provider = Provider()

    vectors = provider.embed(texts)

    assert vectors == [[float(len(text))] * DIMENSIONS for text in texts]
    bodies = [json.loads(request.content) for request in provider.requests]
    assert [len(body["input"]) for body in bodies] == [EMBEDDING_BATCH, 6]
    assert {(body["model"], body["dimensions"]) for body in bodies} == {("test-embedding", 4)}
    assert provider.requests[0].headers["Authorization"] == f"Bearer {API_KEY}"


def wrong(change: str) -> Any:
    def reply(body: dict[str, Any]) -> httpx2.Response:
        response = json.loads(Provider.vectors(body).content)
        if change == "missing":
            response["data"].pop()
        else:
            response["data"][0]["embedding"] = [0.0] * (DIMENSIONS + 1)
        return httpx2.Response(200, json=response)

    return reply


def status(code: int) -> Any:
    def reply(_: dict[str, Any]) -> httpx2.Response:
        message = f"provider says: key {API_KEY} is wrong"
        return httpx2.Response(code, json={"error": {"message": message, "type": "x"}})

    return reply


def connection_refused(_: dict[str, Any]) -> httpx2.Response:
    raise httpx2.ConnectError("refused")


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        pytest.param(wrong("missing"), "BAD_RESPONSE", id="a-vector-missing"),
        pytest.param(wrong("dimensions"), "BAD_RESPONSE", id="wrong-dimensions"),
        pytest.param(status(429), "RATE_LIMITED", id="429"),
        pytest.param(status(500), "UNAVAILABLE", id="500"),
        pytest.param(status(400), "REJECTED", id="400"),
        pytest.param(status(401), "REJECTED", id="401"),
        pytest.param(connection_refused, "UNAVAILABLE", id="connection"),
    ],
)
def test_failures_become_a_code_without_the_providers_text(reply: Any, code: str) -> None:
    with pytest.raises(LLMError) as error:
        Provider(reply).embed(["one", "two"])
    assert error.value.code == code
    assert str(error.value) == code
    # Nothing of the provider's error travels with ours (raise ... from None).
    assert error.value.__cause__ is None
    assert error.value.__context__ is None or error.value.__suppress_context__


def test_only_the_gateway_imports_openai() -> None:
    # Architecture rule (§4): one place owns the provider, its retries, keys and costs.
    importers = sorted(
        str(path.relative_to(ROOT))
        for folder in ("agent", "app", "db", "services", "mock_carrier", "evals", "tools")
        for path in (ROOT / folder).rglob("*.py")
        if any(
            line.strip().startswith(("import openai", "from openai"))
            for line in path.read_text().splitlines()
        )
    )
    assert importers == ["agent/llm_gateway.py"]


def check(reply: Any) -> tuple[ToolCheck, list[httpx2.Request]]:
    requests: list[httpx2.Request] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return reply(json.loads(request.content))

    async def run() -> ToolCheck:
        http = httpx2.AsyncClient(transport=httpx2.MockTransport(handle))
        async with AsyncOpenAI(api_key=API_KEY, http_client=http, max_retries=0) as client:
            return await check_tools(client, "test-model", [TOOL])

    return asyncio.run(run()), requests


TOOL = {
    "type": "function",
    "name": "get_order",
    "description": "d",
    "parameters": {"type": "object"},
    "strict": True,
}


def accepted(body: dict[str, Any]) -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "id": "resp_1",
            "object": "response",
            "created_at": 0,
            "status": "completed",
            "model": body["model"],
            "output": [],
        },
    )


def test_the_tools_go_to_openai_once_with_nothing_stored() -> None:
    result, requests = check(accepted)

    assert result == ToolCheck(accepted=True)
    [request] = requests
    body = json.loads(request.content)
    assert (request.url.path, body["tools"], body["store"]) == ("/v1/responses", [TOOL], False)


def test_a_refused_schema_names_the_tool_but_not_the_providers_message() -> None:
    def refused(_: dict[str, Any]) -> httpx2.Response:
        error = {
            "message": f"Invalid schema for function 'get_order' (key {API_KEY})",
            "type": "invalid_request_error",
            "param": "tools[0].parameters",
            "code": "invalid_function_parameters",
        }
        return httpx2.Response(400, json={"error": error})

    result, _ = check(refused)
    assert result == ToolCheck(
        accepted=False, code="invalid_function_parameters", param="tools[0].parameters"
    )
    assert API_KEY not in repr(result)


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        pytest.param(status(429), "RATE_LIMITED", id="429"),
        pytest.param(status(500), "UNAVAILABLE", id="500"),
        pytest.param(status(401), "REJECTED", id="401"),
        pytest.param(connection_refused, "UNAVAILABLE", id="connection"),
    ],
)
def test_other_failures_of_the_check_are_llm_errors(reply: Any, code: str) -> None:
    with pytest.raises(LLMError) as error:
        check(reply)
    assert error.value.code == code
    assert error.value.__cause__ is None


# ---------------------------------------------------------------- model turns

REQUEST = ModelRequest(
    instructions="Answer briefly.",
    input_items=[{"role": "user", "content": "Where is ORD-1001?"}],
    tools=[TOOL],
)


SENT: list[httpx2.Request] = []


def turn(
    reply: Any,
    request: ModelRequest = REQUEST,
    *,
    model: str = "gpt-5-mini",
    effort: str | None = "low",
) -> tuple[ModelTurn, list[dict[str, Any]]]:
    bodies: list[dict[str, Any]] = []
    SENT.clear()

    def handle(request: httpx2.Request) -> httpx2.Response:
        SENT.append(request)
        bodies.append(json.loads(request.content))
        return reply(bodies[-1])

    async def run() -> ModelTurn:
        http = httpx2.AsyncClient(transport=httpx2.MockTransport(handle))
        async with AsyncOpenAI(api_key=API_KEY, http_client=http, max_retries=0) as client:
            return await OpenAIModel(client, model, effort).respond(request)

    return asyncio.run(run()), bodies


def answer(*items: dict[str, Any], **usage: Any) -> Any:
    return lambda _: httpx2.Response(200, json=response_body(*items, **usage))


def test_a_turn_sends_the_whole_input_and_stores_nothing() -> None:
    _, [body] = turn(answer(message_item("Shipped.")))

    assert body == {
        "model": "gpt-5-mini",
        "instructions": "Answer briefly.",
        "input": REQUEST.input_items,
        "tools": [TOOL],
        "tool_choice": "auto",
        "parallel_tool_calls": True,
        "max_output_tokens": 4096,
        "store": False,
        "reasoning": {"effort": "low"},
        "include": ["reasoning.encrypted_content"],
    }


def test_a_turn_may_take_a_minute_where_embeddings_get_twenty_seconds() -> None:
    turn(answer(message_item("Shipped.")))
    assert SENT[0].extensions["timeout"]["read"] == TURN_TIMEOUT_SECONDS == 60.0


def test_without_a_reasoning_effort_no_reasoning_is_asked_for() -> None:
    _, [body] = turn(answer(message_item("Shipped.")), effort=None)
    assert "reasoning" not in body and "include" not in body


def test_without_tools_no_tool_options_are_sent() -> None:
    request = ModelRequest(instructions="x", input_items=REQUEST.input_items, tools=[])
    _, [body] = turn(answer(message_item("Hello.")), request)
    assert not {"tools", "tool_choice", "parallel_tool_calls"} & set(body)


def test_tools_can_be_switched_off_for_a_final_answer() -> None:
    request = ModelRequest(
        instructions="x", input_items=REQUEST.input_items, tools=[TOOL], tool_choice="none"
    )
    _, [body] = turn(answer(message_item("Done.")), request)
    assert body["tool_choice"] == "none"


def test_output_items_come_back_exactly_as_openai_sent_them() -> None:
    reasoning = {**reasoning_item(), "a_field_added_later": {"kept": True}}
    call = function_call_item("get_order", {"order_number": "ORD-1001"})

    result, _ = turn(answer(reasoning, call))

    # Unknown fields and the encrypted reasoning survive: the next turn replays them.
    assert result.output_items == [reasoning, call]


def test_calls_and_text_are_read_from_the_items_in_order() -> None:
    first = function_call_item("get_order", {"order_number": "ORD-1001"}, "call_1")
    second = function_call_item("list_recent_orders", {"limit": None}, "call_2")

    result, _ = turn(answer(reasoning_item(), first, second, message_item("Checking.")))

    assert [(c.call_id, c.name, json.loads(c.arguments)) for c in result.function_calls] == [
        ("call_1", "get_order", {"order_number": "ORD-1001"}),
        ("call_2", "list_recent_orders", {"limit": None}),
    ]
    assert result.text == "Checking."
    assert result.incomplete_reason is None


def test_a_refusal_is_what_the_user_reads() -> None:
    refusal = {
        **message_item(""),
        "content": [{"type": "refusal", "refusal": "I can't help with that."}],
    }
    result, _ = turn(answer(refusal))
    assert result.text == "I can't help with that."


def test_an_incomplete_turn_says_why() -> None:
    result, _ = turn(answer(reasoning_item(), incomplete="max_output_tokens"))
    assert (result.incomplete_reason, result.text, result.function_calls) == (
        "max_output_tokens",
        "",
        [],
    )


def test_usage_and_cost_are_counted() -> None:
    result, _ = turn(
        answer(
            message_item("Shipped."),
            input_tokens=1000,
            cached_tokens=400,
            output_tokens=500,
            reasoning_tokens=300,
            model="gpt-5-mini-2025-08-07",
        )
    )
    assert result.usage == Usage(
        input_tokens=1000, cached_tokens=400, output_tokens=500, reasoning_tokens=300
    )
    assert result.model == "gpt-5-mini-2025-08-07"
    assert result.cost_usd_micros == 1_160  # 600 × 0.25 + 400 × 0.025 + 500 × 2.00


@pytest.mark.parametrize(
    ("model", "usage", "micros"),
    [
        pytest.param("gpt-5", (1_000_000, 0, 0), 1_250_000, id="a-million-input-tokens"),
        pytest.param("gpt-5", (0, 0, 1_000_000), 10_000_000, id="a-million-output-tokens"),
        pytest.param("gpt-5-nano", (100, 100, 0), 1, id="cached-rounds-half-up"),
        pytest.param("gpt-5-nano", (0, 0, 1), 0, id="under-half-rounds-down"),
        pytest.param("gpt-5-mini-2025-08-07", (0, 0, 1), 2, id="a-dated-snapshot"),
        pytest.param("test-model", (1000, 0, 1000), None, id="unknown-model"),
    ],
)
def test_cost_in_micro_usd(model: str, usage: tuple[int, int, int], micros: int | None) -> None:
    tokens_in, cached, tokens_out = usage
    counted = Usage(
        input_tokens=tokens_in, cached_tokens=cached, output_tokens=tokens_out, reasoning_tokens=0
    )
    assert cost_usd_micros(model, counted) == micros


def malformed(change: str) -> bytes:
    body = response_body(function_call_item("get_order", {}))
    if change == "no-usage":
        del body["usage"]
    elif change == "call-without-id":
        del body["output"][0]["call_id"]
    elif change == "failed":
        body["status"] = "failed"
    elif change == "output-not-a-list":
        body["output"] = {"type": "message"}
    elif change == "item-not-an-object":
        body["output"] = ["text"]
    elif change == "content-part-not-an-object":
        body["output"] = [{**message_item("x"), "content": ["x"]}]
    else:
        return b"{not json"
    return json.dumps(body).encode()


@pytest.mark.parametrize(
    "change",
    [
        "no-usage",
        "call-without-id",
        "failed",
        "output-not-a-list",
        "item-not-an-object",
        "content-part-not-an-object",
        "json",
    ],
)
def test_a_malformed_response_is_a_bad_response(change: str) -> None:
    with pytest.raises(LLMError) as error:
        parse_turn(malformed(change), priced_as="gpt-5-mini")
    assert error.value.code == "BAD_RESPONSE"
    assert error.value.__cause__ is None


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        pytest.param(status(429), "RATE_LIMITED", id="429"),
        pytest.param(status(500), "UNAVAILABLE", id="500"),
        pytest.param(status(400), "REJECTED", id="400"),
        pytest.param(connection_refused, "UNAVAILABLE", id="connection"),
    ],
)
def test_a_failed_turn_is_a_code_without_the_providers_text(reply: Any, code: str) -> None:
    with pytest.raises(LLMError) as error:
        turn(reply)
    assert (error.value.code, str(error.value)) == (code, code)
    assert error.value.__cause__ is None
