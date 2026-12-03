"""The send_email tool: an adapter over services/email.py."""

import uuid

from pydantic import BaseModel
from sqlalchemy import select

from app.auth import Scope
from db.models import EmailStatus, User
from db.session import tenant_session
from services.email import EmailRefusal, EmailRefused, EmailRequest, enqueue_email
from tools.registry import SideEffect, ToolContext, ToolError, ToolSpec

REFUSALS = {
    EmailRefusal.RECIPIENT_NOT_ALLOWED: (
        "That address may not receive email from this user. Buyers can only email "
        "themselves; nobody can email an address outside the marketplace."
    ),
    EmailRefusal.KEY_REUSED: "This call was already used for a different email.",
}


class QueuedEmailView(BaseModel):
    email_id: uuid.UUID
    status: EmailStatus  # "pending": queued, sent shortly
    replayed: bool  # True: this exact call had already queued it


async def send_email(ctx: ToolContext, args: EmailRequest) -> QueuedEmailView:
    async with tenant_session(ctx.sessions, ctx.auth.tenant_id) as session:
        # Tokens live up to 15 minutes (ADR-0004); a deactivated sender sends nothing.
        active = await session.scalar(
            select(User.is_active).where(
                User.tenant_id == ctx.auth.tenant_id, User.id == ctx.auth.user_id
            )
        )
        if not active:
            raise ToolError("USER_INACTIVE", "This account is no longer active.")
        try:
            queued = await enqueue_email(
                session, ctx.auth, ctx.run_id, ctx.call_id, args, now=ctx.now
            )
        except EmailRefused as refused:
            raise ToolError(refused.refusal, REFUSALS[refused.refusal]) from None
    return QueuedEmailView(email_id=queued.email_id, status=queued.status, replayed=queued.replayed)


SEND_EMAIL = ToolSpec(
    name="send_email",
    description=(
        "Email a user of this marketplace (a buyer can only email themselves). Use it only "
        "when the user asks for an email. Plain text; it is queued and sent shortly."
    ),
    args=EmailRequest,
    fn=send_email,
    scopes=frozenset({Scope.EMAIL_SEND}),
    side_effect=SideEffect.WRITE,
    timeout_s=5.0,
)
