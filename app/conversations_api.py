"""The /conversations endpoints (api.md): conversations, and the messages that start runs."""

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Response
from pydantic import BaseModel, ConfigDict, StringConstraints

from app.auth import AuthContext, Scope
from app.dependencies import AppSettingsDep, DbSessionsDep, RedisDep, require_scope
from app.errors import IdempotencyKeyReusedError, NotFoundError
from db.models import MessageRole
from db.session import tenant_session
from services import conversations, runs

router = APIRouter(prefix="/conversations", tags=["conversations"])

Chatter = Annotated[AuthContext, Depends(require_scope(Scope.CONVERSATIONS))]
# Chosen by the client and stored with the run: visible ASCII, no spaces (OD-3).
IdempotencyKey = Annotated[str | None, Header(alias="Idempotency-Key", pattern=r"^[!-~]{1,128}$")]


class ConversationResponse(BaseModel):
    id: uuid.UUID
    created_at: datetime


class MessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


class RunAccepted(BaseModel):
    run_id: uuid.UUID


class MessageResponse(BaseModel):
    id: uuid.UUID
    role: MessageRole
    content: str
    run_id: uuid.UUID | None
    created_at: datetime


class MessagesResponse(BaseModel):
    conversation_id: uuid.UUID
    messages: list[MessageResponse]


@router.post("", status_code=201)
async def create_conversation(auth: Chatter, sessions: DbSessionsDep) -> ConversationResponse:
    async with tenant_session(sessions, auth.tenant_id) as session:
        conversation = await conversations.create_conversation(session, auth)
    return ConversationResponse(id=conversation.id, created_at=conversation.created_at)


@router.post("/{conversation_id}/messages", status_code=202)
async def post_message(
    conversation_id: uuid.UUID,
    body: MessageRequest,
    auth: Chatter,
    sessions: DbSessionsDep,
    redis: RedisDep,
    settings: AppSettingsDep,
    response: Response,
    key: IdempotencyKey = None,
) -> RunAccepted:
    async with tenant_session(sessions, auth.tenant_id) as session:
        try:
            posted = await conversations.post_message(
                session,
                auth,
                conversation_id,
                body.content,
                key=key,
                model=settings.openai_model,
                now=datetime.now(UTC),
            )
        except conversations.KeyReused:
            raise IdempotencyKeyReusedError(
                "This Idempotency-Key was already used for a different message."
            ) from None
    if posted is None:
        raise NotFoundError("Conversation not found.")
    if posted.replayed:
        response.headers["Idempotent-Replayed"] = "true"
    else:
        # Only after the commit: a worker must never be told about a run it cannot see.
        await runs.enqueue_run(redis, auth.tenant_id, posted.run_id)
    return RunAccepted(run_id=posted.run_id)


@router.get("/{conversation_id}/messages")
async def list_messages(
    conversation_id: uuid.UUID, auth: Chatter, sessions: DbSessionsDep
) -> MessagesResponse:
    async with tenant_session(sessions, auth.tenant_id) as session:
        messages = await conversations.list_messages(session, auth, conversation_id)
    if messages is None:
        raise NotFoundError("Conversation not found.")
    return MessagesResponse(
        conversation_id=conversation_id,
        messages=[
            MessageResponse(
                id=message.id,
                role=message.role,
                content=message.content,
                run_id=message.run_id,
                created_at=message.created_at,
            )
            for message in messages
        ],
    )
