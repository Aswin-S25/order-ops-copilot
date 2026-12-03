"""The embedding gateway over a fake transport: batching, ordering, validation, errors."""

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx2
import pytest
from openai import AsyncOpenAI

from agent.llm_gateway import (
    EMBEDDING_BATCH,
    LLMError,
    OpenAIEmbedder,
    ToolCheck,
    check_tools,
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
