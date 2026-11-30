"""Shared test helpers (plain functions, importable as tests.support)."""

import asyncio
import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from sqlalchemy import insert, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import MigrationSettings, Settings
from db.engine import create_engine
from db.models import (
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

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TEST_DATABASE = "orderops_test"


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
    """Real credentials from .env, but always pointed at the orderops_test database."""
    base = Settings()
    test_db_url = (
        make_url(base.database_url.get_secret_value())
        .set(database=TEST_DATABASE)
        .render_as_string(hide_password=False)
    )
    return Settings(database_url=test_db_url, env="test", **overrides)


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


def add_refund(
    tenant_slug: str, order_number: str, amount_minor: int, status: RefundStatus
) -> None:
    """Insert a refund on a seeded order of asha's, as app_user.

    The schema refuses a refund without its history, so this also writes the conversation,
    the finished run, its tool step and the approval it consumed (asked by asha, decided by
    meera: maker-checker holds).
    """
    tenant_id = seed_id(tenant_slug)
    asha, meera = seed_id(tenant_slug, "user", "asha"), seed_id(tenant_slug, "user", "meera")
    order_id = seed_id(tenant_slug, "order", order_number)
    conversation_id, run_id, step_id, approval_id = (uuid.uuid4() for _ in range(4))
    call_id = f"call_{uuid.uuid4().hex}"
    args = {"order_id": str(order_id), "amount_minor": amount_minor}
    now = datetime.now(UTC)

    def sha256(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()

    rows = [
        (Conversation, {"id": conversation_id, "user_id": asha}),
        (
            AgentRun,
            {
                "id": run_id,
                "conversation_id": conversation_id,
                "principal_user_id": asha,
                "status": RunStatus.COMPLETED,
                "stop_reason": StopReason.FINAL_ANSWER,
                "config_version": "test",
                "model": "test-model",
                "deadline_at": now + timedelta(minutes=5),
            },
        ),
        (
            AgentStep,
            {
                "id": step_id,
                "run_id": run_id,
                "seq": 1,
                "kind": StepKind.TOOL_CALL,
                "status": StepStatus.SUCCEEDED,
                "call_id": call_id,
                "tool_name": "create_refund",
                "args": args,
            },
        ),
        (
            Approval,
            {
                "id": approval_id,
                "run_id": run_id,
                "step_id": step_id,
                "call_id": call_id,
                "tool_name": "create_refund",
                "args": args,
                "args_hash": sha256(call_id),  # well-formed is enough: nothing checks it here
                "status": ApprovalStatus.CONSUMED,
                "requested_by": asha,
                "decided_by": meera,
                "decided_at": now,
                "consumed_at": now,
                "expires_at": now + timedelta(days=1),
            },
        ),
        (
            Refund,
            {
                "order_id": order_id,
                "amount_minor": amount_minor,
                "currency": "INR",
                "reason": RefundReason.DAMAGED,
                "status": status,
                "idempotency_key": sha256(f"{run_id}{call_id}"),
                "requested_by": asha,
                "approval_id": approval_id,
                "created_by_run_id": run_id,
            },
        ),
    ]

    async def run() -> None:
        engine = create_engine(integration_settings())
        try:
            async with tenant_session(create_session_factory(engine), tenant_id) as session:
                for model, values in rows:
                    await session.execute(insert(model).values(tenant_id=tenant_id, **values))
        finally:
            await engine.dispose()

    asyncio.run(run())
