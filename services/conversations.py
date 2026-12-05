"""Conversations and their messages. Every message starts a run (OD-3), queued for a worker."""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import Select, and_, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from agent.loop import LoopState
from agent.prompts import CONFIG_VERSION
from app.auth import AuthContext
from db.models import AgentRun, Conversation, Message, MessageRole, RunRoute, RunStatus

# From the moment the message arrives, so time spent waiting in the queue counts too.
RUN_DEADLINE = timedelta(minutes=2)


class KeyReused(Exception):
    """The Idempotency-Key already started a run for a different message."""


@dataclass(frozen=True)
class Posted:
    run_id: uuid.UUID
    replayed: bool  # the key was used before, and this is the run it started


def own_conversation(auth: AuthContext, conversation_id: uuid.UUID) -> Select[tuple[uuid.UUID]]:
    # Owner only: support staff do not read other people's conversations.
    return select(Conversation.id).where(
        Conversation.tenant_id == auth.tenant_id,
        Conversation.id == conversation_id,
        Conversation.user_id == auth.user_id,
    )


async def create_conversation(session: AsyncSession, auth: AuthContext) -> Conversation:
    conversation = Conversation(id=uuid.uuid4(), tenant_id=auth.tenant_id, user_id=auth.user_id)
    session.add(conversation)
    await session.flush()  # created_at comes back from the database
    return conversation


async def post_message(
    session: AsyncSession,
    auth: AuthContext,
    conversation_id: uuid.UUID,
    content: str,
    *,
    key: str | None,
    model: str,
    now: datetime,
) -> Posted | None:
    """Store the message and the queued run it starts, or return the run its key started.

    None when the conversation is not the caller's. Raises KeyReused when the key started
    a run for another message.
    """
    if await session.scalar(own_conversation(auth, conversation_id)) is None:
        return None
    # Insert first and let the unique key decide: two requests with the same key at the
    # same moment both get here, and the second waits for the first to commit, then
    # inserts nothing. Checking for the key before inserting would let both through.
    run_id = await session.scalar(
        insert(AgentRun)
        .values(
            id=uuid.uuid4(),
            tenant_id=auth.tenant_id,
            conversation_id=conversation_id,
            principal_user_id=auth.user_id,
            route=RunRoute.AGENT,  # until the Phase 5 router
            status=RunStatus.QUEUED,
            config_version=CONFIG_VERSION,
            model=model,
            client_request_key=key,
            deadline_at=now + RUN_DEADLINE,
            checkpoint=LoopState.start(content).model_dump(mode="json"),
        )
        .on_conflict_do_nothing(
            index_elements=[
                AgentRun.tenant_id,
                AgentRun.principal_user_id,
                AgentRun.client_request_key,
            ]
        )
        .returning(AgentRun.id)
    )
    if run_id is None:
        return await replay(session, auth, conversation_id, content, key)
    session.add(
        Message(
            tenant_id=auth.tenant_id,
            conversation_id=conversation_id,
            role=MessageRole.USER,
            content=content,
            run_id=run_id,
        )
    )
    await session.execute(
        update(Conversation)
        .where(Conversation.tenant_id == auth.tenant_id, Conversation.id == conversation_id)
        .values(updated_at=func.now())
    )
    return Posted(run_id, replayed=False)


async def replay(
    session: AsyncSession,
    auth: AuthContext,
    conversation_id: uuid.UUID,
    content: str,
    key: str | None,
) -> Posted:
    """The run this key started, if it was started by this same message."""
    original = (
        await session.execute(
            select(AgentRun.id, AgentRun.conversation_id, Message.content)
            .join(
                Message,
                and_(
                    Message.tenant_id == AgentRun.tenant_id,
                    Message.run_id == AgentRun.id,
                    Message.role == MessageRole.USER,
                ),
            )
            .where(
                AgentRun.tenant_id == auth.tenant_id,
                AgentRun.principal_user_id == auth.user_id,
                AgentRun.client_request_key == key,
            )
        )
    ).one()
    if (original.conversation_id, original.content) != (conversation_id, content):
        raise KeyReused
    return Posted(original.id, replayed=True)


async def list_messages(
    session: AsyncSession, auth: AuthContext, conversation_id: uuid.UUID
) -> list[Message] | None:
    """The conversation's messages, oldest first; None when it is not the caller's."""
    if await session.scalar(own_conversation(auth, conversation_id)) is None:
        return None
    messages = await session.scalars(
        select(Message)
        .where(Message.tenant_id == auth.tenant_id, Message.conversation_id == conversation_id)
        .order_by(Message.created_at, Message.id)
    )
    return list(messages)
