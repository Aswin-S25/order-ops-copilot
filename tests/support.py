"""Shared test helpers (plain functions, importable as tests.support)."""

import asyncio
import hashlib
import json
import math
import re
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from alembic import command
from alembic.config import Config
from sqlalchemy import insert, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from agent.llm_gateway import LLMError, ModelRequest, ModelTurn, parse_turn
from agent.loop import LoopState
from app.config import MigrationSettings, Settings
from db.engine import create_engine
from db.models import (
    EMBEDDING_DIMENSIONS,
    AgentRun,
    AgentStep,
    Approval,
    ApprovalStatus,
    Conversation,
    Refund,
    RefundReason,
    RefundStatus,
    RunStatus,
    StepKind,
    StepStatus,
    StopReason,
)
from db.seed import seed, seed_id
from db.session import create_session_factory, tenant_session
from services.email import MailerError, OutgoingEmail
from services.keys import args_hash, idempotency_key
from services.refunds import CREATE_REFUND, RefundRequest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TEST_DATABASE = "orderops_test"
TEST_REDIS_DB = 15  # dev uses 0: test jobs never reach a dev worker


def make_settings(**overrides: Any) -> Settings:
    """Hermetic settings for unit tests: never reads .env, never touches real infra."""
    values: dict[str, Any] = {
        "env": "test",
        "database_url": "postgresql+asyncpg://u:p@127.0.0.1:5433/db",
        "redis_url": "redis://127.0.0.1:6379/0",
        "openai_api_key": "sk-test",
        "openai_model": "test-model",
        "jwt_secret": "unit-test-signing-key-not-a-real-secret",
        **overrides,
    }
    return Settings(_env_file=None, **values)


def integration_settings(**overrides: Any) -> Settings:
    """Real credentials from .env, but always pointed at orderops_test and Redis database 15."""
    base = Settings()
    test_db_url = (
        make_url(base.database_url.get_secret_value())
        .set(database=TEST_DATABASE)
        .render_as_string(hide_password=False)
    )
    test_redis_url = (
        urlsplit(base.redis_url.get_secret_value())._replace(path=f"/{TEST_REDIS_DB}").geturl()
    )
    values = {"database_url": test_db_url, "redis_url": test_redis_url, "env": "test"}
    return Settings(**(values | overrides))


def owner_test_url() -> str:
    """app_owner credentials from .env, always pointed at orderops_test.

    Migration tests downgrade to an empty schema, so they must never reach the dev database.
    """
    url = MigrationSettings().database_owner_url.get_secret_value()
    return make_url(url).set(database=TEST_DATABASE).render_as_string(hide_password=False)


def alembic_config(database_url: str | None = None) -> Config:
    """Alembic run in-process. Offline (--sql) mode needs no URL."""
    config = Config(toml_file=str(PROJECT_ROOT / "pyproject.toml"))
    config.attributes["configure_logging"] = False  # keep pytest's log capture
    if database_url is not None:
        config.attributes["database_url"] = database_url
    return config


async def empty_test_database() -> None:
    """Delete all application data in orderops_test. TRUNCATE needs the owner role."""
    engine = create_async_engine(owner_test_url())
    try:
        async with engine.begin() as conn:
            # CASCADE follows every foreign key that leads to tenants: all application data.
            await conn.execute(text("TRUNCATE tenants CASCADE"))
    finally:
        await engine.dispose()


def query_as_tenant(tenant_id: uuid.UUID, sql: str, **params: Any) -> list[Any]:
    """One query as app_user, inside a transaction scoped to `tenant_id`."""

    async def run() -> list[Any]:
        engine = create_engine(integration_settings())
        try:
            async with tenant_session(create_session_factory(engine), tenant_id) as session:
                return list((await session.execute(text(sql), params)).all())
        finally:
            await engine.dispose()

    return asyncio.run(run())


def seed_test_database(password: str) -> None:
    """orderops_test at head, emptied, then seeded as app_user (the way production writes)."""
    command.upgrade(alembic_config(owner_test_url()), "head")

    async def run() -> None:
        await empty_test_database()
        engine = create_engine(integration_settings())
        try:
            await seed(engine, password=password, now=datetime.now(UTC))
        finally:
            await engine.dispose()

    asyncio.run(run())


Rows = list[tuple[type[Any], dict[str, Any]]]
DECIDED = {ApprovalStatus.APPROVED, ApprovalStatus.REJECTED, ApprovalStatus.CONSUMED}


@dataclass(frozen=True)
class RefundCall:
    """A create_refund call with its approval: what the worker resumes (architecture.md §7)."""

    tenant_id: uuid.UUID
    run_id: uuid.UUID
    call_id: str
    approval_id: uuid.UUID
    request: RefundRequest
    expires_at: datetime


def run_rows(
    tenant_slug: str, principal: str, *, finished: bool, question: str | None = None
) -> tuple[uuid.UUID, Rows]:
    """A conversation and one agent run in it, acting for `principal`.

    With a `question`, the run starts from it, as a stored run would (agent/ledger.py).
    """
    principal_id = seed_id(tenant_slug, "user", principal)
    conversation_id, run_id = uuid.uuid4(), uuid.uuid4()
    rows: Rows = [
        (Conversation, {"id": conversation_id, "user_id": principal_id}),
        (
            AgentRun,
            {
                "id": run_id,
                "conversation_id": conversation_id,
                "principal_user_id": principal_id,
                "status": RunStatus.COMPLETED if finished else RunStatus.RUNNING,
                "stop_reason": StopReason.FINAL_ANSWER if finished else None,
                "config_version": "test",
                "model": "test-model",
                "deadline_at": datetime.now(UTC) + timedelta(minutes=5),
                "checkpoint": (
                    LoopState.start(question).model_dump(mode="json") if question else None
                ),
            },
        ),
    ]
    return run_id, rows


def refund_call_rows(
    tenant_slug: str,
    request: RefundRequest,
    *,
    requester: str,
    approver: str,
    approval_status: ApprovalStatus,
    finished: bool,
) -> tuple[RefundCall, Rows]:
    """The conversation, run, tool step and approval behind one create_refund call.

    The schema refuses a refund without this history. Maker-checker holds as long as the
    requester and approver differ.
    """
    tenant_id = seed_id(tenant_slug)
    requested_by = seed_id(tenant_slug, "user", requester)
    run_id, rows = run_rows(tenant_slug, requester, finished=finished)
    step_id, approval_id = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(UTC)
    call = RefundCall(
        tenant_id=tenant_id,
        run_id=run_id,
        call_id=f"call_{uuid.uuid4().hex}",
        approval_id=approval_id,
        request=request,
        expires_at=now + timedelta(days=1),
    )
    args = request.model_dump(mode="json")
    hashed = args_hash(CREATE_REFUND, args, run_id, call.call_id)
    decided = approval_status in DECIDED
    rows += [
        (
            AgentStep,
            {
                "id": step_id,
                "run_id": run_id,
                "seq": 1,
                "kind": StepKind.TOOL_CALL,
                "status": StepStatus.SUCCEEDED if finished else StepStatus.AWAITING_APPROVAL,
                "call_id": call.call_id,
                "tool_name": CREATE_REFUND,
                "args": args,
                "args_hash": hashed,
            },
        ),
        (
            Approval,
            {
                "id": approval_id,
                "run_id": run_id,
                "step_id": step_id,
                "call_id": call.call_id,
                "tool_name": CREATE_REFUND,
                "args": args,
                "args_hash": hashed,
                "status": approval_status,
                "requested_by": requested_by,
                "decided_by": seed_id(tenant_slug, "user", approver) if decided else None,
                "decided_at": now if decided else None,
                "consumed_at": now if approval_status == ApprovalStatus.CONSUMED else None,
                "expires_at": call.expires_at,
            },
        ),
    ]
    return call, rows


def insert_rows(tenant_id: uuid.UUID, rows: Rows) -> None:
    """Insert rows in order as app_user, in one transaction scoped to `tenant_id`."""

    async def run() -> None:
        engine = create_engine(integration_settings())
        try:
            async with tenant_session(create_session_factory(engine), tenant_id) as session:
                for model, values in rows:
                    await session.execute(insert(model).values(tenant_id=tenant_id, **values))
        finally:
            await engine.dispose()

    asyncio.run(run())


def add_refund_call(
    tenant_slug: str,
    request: RefundRequest,
    *,
    requester: str = "asha",
    approver: str = "meera",
    approval_status: ApprovalStatus = ApprovalStatus.APPROVED,
) -> RefundCall:
    """A create_refund call paused on its approval, ready for execute_refund."""
    call, rows = refund_call_rows(
        tenant_slug,
        request,
        requester=requester,
        approver=approver,
        approval_status=approval_status,
        finished=False,
    )
    insert_rows(call.tenant_id, rows)
    return call


def add_refund(
    tenant_slug: str, order_number: str, amount_minor: int, status: RefundStatus
) -> None:
    """A finished refund on a seeded order of asha's, with the consumed approval behind it."""
    request = RefundRequest(
        order_id=seed_id(tenant_slug, "order", order_number),
        amount_minor=amount_minor,
        currency="INR",
        reason=RefundReason.DAMAGED,
    )
    call, rows = refund_call_rows(
        tenant_slug,
        request,
        requester="asha",
        approver="meera",
        approval_status=ApprovalStatus.CONSUMED,
        finished=True,
    )
    refund = {
        "order_id": request.order_id,
        "amount_minor": amount_minor,
        "currency": request.currency,
        "reason": request.reason,
        "status": status,
        "idempotency_key": idempotency_key(call.run_id, call.call_id),
        "requested_by": seed_id(tenant_slug, "user", "asha"),
        "approval_id": call.approval_id,
        "created_by_run_id": call.run_id,
    }
    insert_rows(call.tenant_id, [*rows, (Refund, refund)])


def add_run(tenant_slug: str, principal: str, *, question: str | None = None) -> uuid.UUID:
    """A running agent run acting for `principal`: what a tool call belongs to."""
    run_id, rows = run_rows(tenant_slug, principal, finished=False, question=question)
    insert_rows(seed_id(tenant_slug), rows)
    return run_id


class MockMailer:
    """Stands in for an email provider and, like a real one, sends each key at most once.

    `failures` makes the next sends fail; `hold` keeps every send waiting until it is set;
    `after_send` runs once the email has gone out (e.g. to crash before the commit).
    """

    def __init__(
        self,
        *,
        failures: int = 0,
        hold: asyncio.Event | None = None,
        after_send: Callable[[], None] | None = None,
    ) -> None:
        self.failures = failures
        self.hold = hold
        self.after_send = after_send
        self.attempts: list[str] = []  # idempotency keys, one per call to send
        self.delivered: dict[str, OutgoingEmail] = {}  # what recipients actually received

    async def send(self, email: OutgoingEmail) -> None:
        self.attempts.append(email.idempotency_key)
        if self.hold is not None:
            await self.hold.wait()
        if self.failures > 0:
            self.failures -= 1
            raise MailerError("UNAVAILABLE")
        self.delivered.setdefault(email.idempotency_key, email)
        if self.after_send is not None:
            self.after_send()


def word_vector(text: str) -> list[float]:
    """A unit vector with one dimension per hashed word: shared words mean similar vectors."""
    vector = [0.0] * EMBEDDING_DIMENSIONS
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        vector[int(hashlib.sha256(word.encode()).hexdigest(), 16) % EMBEDDING_DIMENSIONS] += 1.0
    norm = math.sqrt(sum(x * x for x in vector)) or 1.0
    return [x / norm for x in vector]


class FakeEmbedder:
    """Stands in for the embedding model: deterministic, offline and free.

    `failing` makes every call raise as the gateway does when the provider is down.
    """

    def __init__(self, *, failing: bool = False) -> None:
        self.failing = failing
        self.calls: list[list[str]] = []

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if self.failing:
            raise LLMError("UNAVAILABLE")
        return [word_vector(text) for text in texts]


# OpenAI strict mode, written from the Structured Outputs documentation and independently
# of tools/registry.py, so it can catch the converter being wrong.
STRICT_KEYWORDS = {
    "type", "description", "enum", "properties", "required", "additionalProperties",
    "items", "anyOf", "minItems", "maxItems", "pattern", "format", "minimum", "maximum",
    "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
}  # fmt: skip
STRICT_FORMATS = {"date-time", "time", "date", "duration", "email", "hostname", "ipv4", "ipv6"}
STRICT_FORMATS |= {"uuid"}
STRICT_TYPES = {"object", "array", "string", "number", "integer", "boolean", "null"}


def assert_strict_node(schema: dict[str, Any], depth: int = 0) -> None:
    assert depth <= 10, "strict mode allows 10 levels of nesting"
    assert set(schema) <= STRICT_KEYWORDS, set(schema) - STRICT_KEYWORDS
    if "anyOf" in schema:
        for branch in schema["anyOf"]:
            assert_strict_node(branch, depth + 1)
        return
    assert schema["type"] in STRICT_TYPES
    if "format" in schema:
        assert schema["format"] in STRICT_FORMATS
    if "enum" in schema:
        assert schema["enum"]
    if schema["type"] == "object":
        assert schema["additionalProperties"] is False
        assert schema["required"] == list(schema["properties"])
        for value in schema["properties"].values():
            assert_strict_node(value, depth + 1)
    if schema["type"] == "array":
        assert_strict_node(schema["items"], depth + 1)


def assert_strict_schema(schema: dict[str, Any]) -> None:
    """Raise unless OpenAI strict mode accepts `schema` as a tool's parameters."""
    assert schema["type"] == "object"  # a root anyOf is not allowed
    assert_strict_node(schema)


Item = dict[str, Any]


# The model, scripted: response bodies shaped like the Responses API's, parsed by the
# gateway's own parse_turn, so a test drives the loop exactly as OpenAI would.
def function_call_item(name: str, arguments: dict[str, Any], call_id: str | None = None) -> Item:
    return {
        "type": "function_call",
        "id": f"fc_{uuid.uuid4().hex}",
        "call_id": call_id or f"call_{uuid.uuid4().hex[:12]}",
        "name": name,
        "arguments": json.dumps(arguments),
        "status": "completed",
    }


def message_item(text: str) -> Item:
    return {
        "type": "message",
        "id": f"msg_{uuid.uuid4().hex}",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def reasoning_item() -> Item:
    return {
        "type": "reasoning",
        "id": f"rs_{uuid.uuid4().hex}",
        "summary": [],
        "encrypted_content": "gAAAA-not-really-encrypted",
    }


def response_body(
    *items: Item,
    input_tokens: int = 100,
    cached_tokens: int = 0,
    output_tokens: int = 20,
    reasoning_tokens: int = 0,
    incomplete: str | None = None,
    model: str = "test-model",
) -> dict[str, Any]:
    return {
        "id": f"resp_{uuid.uuid4().hex}",
        "object": "response",
        "created_at": 0,
        "model": model,
        "status": "incomplete" if incomplete else "completed",
        "incomplete_details": {"reason": incomplete} if incomplete else None,
        "output": list(items),
        "usage": {
            "input_tokens": input_tokens,
            "input_tokens_details": {"cached_tokens": cached_tokens},
            "output_tokens": output_tokens,
            "output_tokens_details": {"reasoning_tokens": reasoning_tokens},
            "total_tokens": input_tokens + output_tokens,
        },
    }


class ScriptedModel:
    """Stands in for OpenAIModel: answers each turn with the next scripted response body."""

    def __init__(self, *bodies: dict[str, Any], model: str = "test-model") -> None:
        self.bodies = list(bodies)
        self.model = model
        self.requests: list[ModelRequest] = []

    async def respond(self, request: ModelRequest) -> ModelTurn:
        self.requests.append(request)
        if not self.bodies:
            raise AssertionError("the model was asked for more turns than the test scripted")
        return parse_turn(json.dumps(self.bodies.pop(0)).encode(), priced_as=self.model)
