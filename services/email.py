import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol

import structlog
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Select, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth import AuthContext
from db.models import EmailOutbox, EmailStatus, EmailTemplate, User, UserRole
from db.session import tenant_session
from services.keys import idempotency_key

MAX_ATTEMPTS = 5
FIRST_RETRY = timedelta(seconds=30)
LONGEST_RETRY = timedelta(hours=1)


class EmailRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    to: str = Field(min_length=3, max_length=320)
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=5000)


class EmailRefusal(StrEnum):
    RECIPIENT_NOT_ALLOWED = "RECIPIENT_NOT_ALLOWED"
    KEY_REUSED = "KEY_REUSED"


class EmailRefused(Exception):
    """The email may not be queued. Raised before anything is written."""

    def __init__(self, refusal: EmailRefusal) -> None:
        super().__init__(refusal)
        self.refusal = refusal


@dataclass(frozen=True)
class QueuedEmail:
    email_id: uuid.UUID
    recipient_id: uuid.UUID
    status: EmailStatus
    replayed: bool


def allowed_recipients(auth: AuthContext) -> Select[tuple[User]]:
    """Who this caller may email: buyers only themselves, support any active user of the tenant."""
    query = select(User).where(User.tenant_id == auth.tenant_id, User.is_active)
    if auth.role is not UserRole.SUPPORT:
        query = query.where(User.id == auth.user_id)
    return query


async def enqueue_email(
    session: AsyncSession,
    auth: AuthContext,
    run_id: uuid.UUID,
    call_id: str,
    request: EmailRequest,
    *,
    now: datetime,
) -> QueuedEmail:
    """Queue one send_email call, at most once. Runs in the caller's transaction."""
    key = idempotency_key(run_id, call_id)
    to_address = request.to.strip().lower()
    payload = {"subject": request.subject, "body": request.body}
    by_key = select(EmailOutbox).where(
        EmailOutbox.tenant_id == auth.tenant_id, EmailOutbox.idempotency_key == key
    )

    new_id = uuid.uuid4()
    queued = await session.scalar(by_key)
    if queued is None:
        recipient = await session.scalar(allowed_recipients(auth).where(User.email == to_address))
        if recipient is None:
            raise EmailRefused(EmailRefusal.RECIPIENT_NOT_ALLOWED)

        await session.execute(
            insert(EmailOutbox)
            .values(
                id=new_id,
                tenant_id=auth.tenant_id,
                idempotency_key=key,
                run_id=run_id,
                recipient_id=recipient.id,
                to_address=recipient.email,
                template=EmailTemplate.MESSAGE,
                payload=payload,
                next_attempt_at=now,
            )
            .on_conflict_do_nothing(index_elements=["tenant_id", "idempotency_key"])
        )
        # Ours, or the one a concurrent call committed first: either way exactly one row.
        queued = (await session.scalars(by_key)).one()

    # One key, one email: the same key with a different email is a bug, not a retry.
    if (queued.to_address, queued.template, queued.payload) != (
        to_address,
        EmailTemplate.MESSAGE,
        payload,
    ):
        raise EmailRefused(EmailRefusal.KEY_REUSED)
    return QueuedEmail(queued.id, queued.recipient_id, queued.status, queued.id != new_id)


@dataclass(frozen=True)
class OutgoingEmail:
    idempotency_key: str  # passed to the provider, which sends each key at most once
    to_address: str
    template: EmailTemplate
    payload: dict[str, Any]


class MailerError(Exception):
    """The provider did not accept the email this time. `code` is ours, never its text."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Mailer(Protocol):
    async def send(self, email: OutgoingEmail) -> None: ...


class LoggingMailer:
    """The dev mailer: records that an email went out instead of sending it. The address and
    the content stay out of the log; the key and template are enough to find the row."""

    def __init__(self) -> None:
        self.logger = structlog.get_logger("services.email")

    async def send(self, email: OutgoingEmail) -> None:
        self.logger.info(
            "email_sent", idempotency_key=email.idempotency_key, template=email.template
        )


def retry_delay(attempts: int) -> timedelta:
    """Wait after the n-th failed attempt: 30 s, 1 min, 2 min, 4 min…, at most an hour."""
    return min(FIRST_RETRY * 2 ** (attempts - 1), LONGEST_RETRY)


async def deliver_next(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    mailer: Mailer,
    *,
    now: datetime,
) -> EmailStatus | None:
    """Deliver this tenant's next due email, in its own transaction. None if nothing is due."""
    async with tenant_session(sessions, tenant_id) as session:
        # SKIP LOCKED: a second dispatcher takes the next email instead of waiting for this one.
        email = await session.scalar(
            select(EmailOutbox)
            .where(
                EmailOutbox.tenant_id == tenant_id,
                EmailOutbox.status == EmailStatus.PENDING,
                EmailOutbox.next_attempt_at <= now,
            )
            .order_by(EmailOutbox.next_attempt_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if email is None:
            return None

        email.attempts += 1
        # The row stays locked while the provider is called, so keep the mailer's timeout short.
        try:
            await mailer.send(
                OutgoingEmail(
                    email.idempotency_key, email.to_address, email.template, email.payload
                )
            )
        except MailerError as error:
            email.last_error = error.code
            if email.attempts >= MAX_ATTEMPTS:
                email.status = EmailStatus.FAILED
            else:
                email.next_attempt_at = now + retry_delay(email.attempts)
        else:
            email.status = EmailStatus.SENT
            email.sent_at = now
            email.last_error = None
        return email.status
