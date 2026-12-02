"""The /admin/policies endpoint (api.md): support staff upload policy documents."""

import uuid
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel

from agent.llm_gateway import LLMError
from app.auth import AuthContext, Scope
from app.dependencies import DbSessionsDep, EmbedderDep, require_scope
from app.errors import UpstreamUnavailableError
from services import policies
from services.policies import PolicyDocumentIn

logger = structlog.get_logger("app.policies")

router = APIRouter(prefix="/admin/policies", tags=["policies"])

PolicyManager = Annotated[AuthContext, Depends(require_scope(Scope.POLICIES_MANAGE))]


class IngestedPolicyResponse(BaseModel):
    document_id: uuid.UUID
    slug: str
    version: int
    chunks: int
    created: bool


@router.post("", status_code=201)
async def ingest_policy(
    document: PolicyDocumentIn,
    auth: PolicyManager,
    sessions: DbSessionsDep,
    embedder: EmbedderDep,
    response: Response,
) -> IngestedPolicyResponse:
    """201 with a new version; 200 if this exact document is already the latest version."""
    try:
        result = await policies.ingest_policy(sessions, auth.tenant_id, document, embedder)
    except LLMError as error:
        logger.warning("policy_embedding_failed", slug=document.slug, code=error.code)
        raise UpstreamUnavailableError("Embeddings are unavailable; try again later.") from None
    if not result.created:
        response.status_code = 200
    return IngestedPolicyResponse(
        document_id=result.document_id,
        slug=result.slug,
        version=result.version,
        chunks=result.chunks,
        created=result.created,
    )
