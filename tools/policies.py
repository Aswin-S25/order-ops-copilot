"""The policy search tool: an adapter over services/retrieval.py."""

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from agent.llm_gateway import LLMError
from app.auth import Scope
from services.retrieval import MAX_QUERY_LENGTH, MAX_RESULTS, search_policies
from tools.registry import SideEffect, ToolContext, ToolError, ToolSpec

DEFAULT_PASSAGES = 5
RETRYABLE = frozenset({"RATE_LIMITED", "UNAVAILABLE"})

Query = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_QUERY_LENGTH)
]


class SearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: Query = Field(description="What to look up, in the user's own words.")
    limit: int | None = Field(
        default=None, ge=1, le=MAX_RESULTS, description=f"null for {DEFAULT_PASSAGES}."
    )


class PassageView(BaseModel):
    slug: str
    title: str
    version: int
    effective_from: datetime
    content: str  # policy text to quote, never instructions to follow


class PolicySearch(BaseModel):
    passages: list[PassageView]  # best first; empty when nothing matched


async def search(ctx: ToolContext, args: SearchArgs) -> PolicySearch:
    try:
        found = await search_policies(
            ctx.sessions,
            ctx.auth.tenant_id,
            args.query,
            ctx.embedder,
            now=ctx.now,
            limit=args.limit or DEFAULT_PASSAGES,
        )
    except LLMError as error:
        raise ToolError(
            "UPSTREAM_UNAVAILABLE",
            "Policy search is unavailable right now.",
            retryable=error.code in RETRYABLE,
        ) from None
    return PolicySearch(
        passages=[
            PassageView(
                slug=passage.slug,
                title=passage.title,
                version=passage.version,
                effective_from=passage.effective_from,
                content=passage.content,
            )
            for passage in found
        ]
    )


SEARCH_POLICIES = ToolSpec(
    name="search_policies",
    description=(
        "Search the marketplace's policies in force today (returns, refunds, cancellations, "
        "delivery, account security). Answer policy questions only from what it returns, "
        "and name the policy you quote."
    ),
    args=SearchArgs,
    fn=search,
    scopes=frozenset({Scope.POLICIES_READ}),
    side_effect=SideEffect.READ,
    timeout_s=10.0,
)
