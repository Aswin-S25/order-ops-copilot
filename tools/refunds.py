"""Refund tools: eligibility (a read) and create_refund (a write that needs approval)."""

import uuid

from pydantic import BaseModel

from app.auth import Scope
from db.models import RefundReason, RefundStatus
from db.session import tenant_session
from services.refunds import (
    CREATE_REFUND,
    Ineligibility,
    RefundRefused,
    RefundRequest,
    Refusal,
    execute_refund,
    get_refund_eligibility,
)
from tools.common import Amount, order_not_found
from tools.orders import OrderIdArgs
from tools.registry import SideEffect, ToolContext, ToolError, ToolSpec

# What each refusal tells the model. The codes themselves come from services/refunds.py.
REFUSALS = {
    Refusal.APPROVAL_NOT_FOUND: "This refund has no approval. A support agent must approve it.",
    Refusal.APPROVAL_MISMATCH: "The approval was given for a different refund.",
    Refusal.APPROVAL_NOT_APPROVED: "The refund was not approved.",
    Refusal.APPROVAL_EXPIRED: "The approval expired before the refund was made.",
    Refusal.USER_INACTIVE: "The account of the requester or the approver is no longer active.",
    Refusal.ORDER_NOT_FOUND: "No order with that id was found for this user.",
    Refusal.NOT_ELIGIBLE: "The order is not eligible for a refund.",
    Refusal.CURRENCY_MISMATCH: "The currency differs from the order's currency.",
    Refusal.REASON_NOT_ALLOWED: "That reason is not allowed for this order.",
    Refusal.EXCEEDS_REMAINDER: "The amount is more than is left to refund on this order.",
}


class EligibilityView(BaseModel):
    order_id: uuid.UUID
    eligible: bool
    reason: Ineligibility | None  # why not, when not eligible
    refund_reasons: list[RefundReason]  # what a refund on this order may cite
    refundable_remainder: Amount


async def check_eligibility(ctx: ToolContext, args: OrderIdArgs) -> EligibilityView:
    async with tenant_session(ctx.sessions, ctx.auth.tenant_id) as session:
        found = await get_refund_eligibility(session, ctx.auth, args.order_id, now=ctx.now)
    if found is None:
        raise order_not_found()
    return EligibilityView(
        order_id=args.order_id,
        eligible=found.eligible,
        reason=found.reason,
        refund_reasons=list(found.refund_reasons),
        refundable_remainder=Amount.of(found.refundable_remainder, found.currency),
    )


GET_REFUND_ELIGIBILITY = ToolSpec(
    name="get_refund_eligibility",
    description=(
        "Whether an order can be refunded now, which reasons a refund may cite, and how much "
        "is left to refund. Check this before proposing a refund."
    ),
    args=OrderIdArgs,
    fn=check_eligibility,
    scopes=frozenset({Scope.REFUNDS_ELIGIBILITY}),
    side_effect=SideEffect.READ,
    timeout_s=5.0,
)


class RefundView(BaseModel):
    refund_id: uuid.UUID
    order_id: uuid.UUID
    amount: Amount
    status: RefundStatus
    replayed: bool  # True: this exact call had already been carried out


async def create_refund(ctx: ToolContext, args: RefundRequest) -> RefundView:
    try:
        async with tenant_session(ctx.sessions, ctx.auth.tenant_id) as session:
            refund = await execute_refund(
                session, ctx.auth.tenant_id, ctx.run_id, ctx.call_id, args, now=ctx.now
            )
    except RefundRefused as refused:
        message = REFUSALS[refused.refusal]
        if refused.detail is not None:
            message = f"{message} ({refused.detail})"  # our own codes, e.g. OUTSIDE_RETURN_WINDOW
        raise ToolError(refused.refusal, message) from None
    return RefundView(
        refund_id=refund.refund_id,
        order_id=refund.order_id,
        amount=Amount.of(refund.amount_minor, refund.currency),
        status=refund.status,
        replayed=refund.replayed,
    )


CREATE_REFUND_TOOL = ToolSpec(
    name=CREATE_REFUND,
    description=(
        "Refund an order, in full or in part. A support agent must approve it first, so "
        "say the refund is waiting for approval. amount_minor is in paise: INR 500.00 is "
        "50000. Use an amount and reason allowed by get_refund_eligibility."
    ),
    args=RefundRequest,  # exactly what the approval's hash covers (Step 3.3)
    fn=create_refund,
    scopes=frozenset({Scope.REFUNDS_REQUEST}),
    side_effect=SideEffect.WRITE,
    timeout_s=10.0,
    requires_approval=True,
)
