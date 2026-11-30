"""Refund eligibility and remainder rules (roadmap Phase 3 exit criterion), no database."""

from datetime import UTC, datetime, timedelta

import pytest

from db.models import (
    Order,
    OrderStatus,
    Refund,
    RefundReason,
    RefundStatus,
    Shipment,
    ShipmentStatus,
)
from services.refunds import (
    OVERDUE_AFTER,
    RETURN_WINDOW,
    Eligibility,
    Ineligibility,
    assess_eligibility,
)

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
TOTAL = 3_497_00
AFTER_DELIVERY = (RefundReason.DAMAGED, RefundReason.WRONG_ITEM, RefundReason.OTHER)
NOT_DELIVERED = (RefundReason.NOT_DELIVERED,)


def order(status: OrderStatus, delivered: timedelta | None = None) -> Order:
    """An order; `delivered` is how long ago it was delivered."""
    return Order(
        status=status,
        total_minor=TOTAL,
        currency="INR",
        delivered_at=NOW - delivered if delivered is not None else None,
    )


def shipment(status: ShipmentStatus, eta_passed: timedelta | None = None) -> Shipment:
    """A shipment; `eta_passed` is how long ago its ETA was (negative: still ahead)."""
    return Shipment(status=status, eta=NOW - eta_passed if eta_passed is not None else None)


def refund(amount_minor: int, status: RefundStatus) -> Refund:
    return Refund(amount_minor=amount_minor, status=status)


def assess(
    the_order: Order, shipments: list[Shipment] | None = None, refunds: list[Refund] | None = None
) -> Eligibility:
    return assess_eligibility(the_order, shipments or [], refunds or [], now=NOW)


def outcome(result: Eligibility) -> Ineligibility | tuple[RefundReason, ...]:
    return result.reason if result.reason is not None else result.refund_reasons


DAY = timedelta(days=1)


def test_the_agreed_policy_values() -> None:
    # Business decisions (PROGRESS.md, 2026-11-28): the boundary tests below use these
    # constants, so only this test notices if a value itself changes.
    assert (RETURN_WINDOW, OVERDUE_AFTER) == (timedelta(days=30), timedelta(days=3))


@pytest.mark.parametrize(
    ("the_order", "shipments", "expected"),
    [
        pytest.param(
            order(OrderStatus.DELIVERED, 2 * DAY), [], AFTER_DELIVERY, id="delivered-recently"
        ),
        pytest.param(
            order(OrderStatus.DELIVERED, 45 * DAY),
            [],
            Ineligibility.OUTSIDE_RETURN_WINDOW,
            id="delivered-long-ago",
        ),
        pytest.param(
            order(OrderStatus.SHIPPED),
            [shipment(ShipmentStatus.LOST, 12 * DAY)],
            NOT_DELIVERED,
            id="lost",
        ),
        pytest.param(
            order(OrderStatus.SHIPPED),
            [shipment(ShipmentStatus.IN_TRANSIT, 4 * DAY)],
            NOT_DELIVERED,
            id="overdue",
        ),
        pytest.param(
            order(OrderStatus.SHIPPED),
            [shipment(ShipmentStatus.IN_TRANSIT, -2 * DAY)],
            Ineligibility.IN_TRANSIT,
            id="on-time",
        ),
        pytest.param(order(OrderStatus.PLACED), [], Ineligibility.NOT_SHIPPED, id="placed"),
        pytest.param(order(OrderStatus.CANCELLED), [], Ineligibility.CANCELLED, id="cancelled"),
        # Fail closed where the data cannot answer the question.
        pytest.param(
            order(OrderStatus.DELIVERED),
            [],
            Ineligibility.DELIVERY_DATE_UNKNOWN,
            id="no-delivery-date",
        ),
        pytest.param(
            order(OrderStatus.SHIPPED), [], Ineligibility.IN_TRANSIT, id="shipped-no-shipment"
        ),
        pytest.param(
            order(OrderStatus.SHIPPED),
            [shipment(ShipmentStatus.IN_TRANSIT)],
            Ineligibility.IN_TRANSIT,
            id="no-eta",
        ),
    ],
)
def test_each_order_situation(
    the_order: Order, shipments: list[Shipment], expected: object
) -> None:
    assert outcome(assess(the_order, shipments)) == expected


@pytest.mark.parametrize(
    ("delivered", "expected"),
    [
        pytest.param(RETURN_WINDOW, AFTER_DELIVERY, id="last-moment-of-the-window"),
        pytest.param(
            RETURN_WINDOW + timedelta(microseconds=1),
            Ineligibility.OUTSIDE_RETURN_WINDOW,
            id="just-after",
        ),
    ],
)
def test_the_return_window_includes_its_last_moment(delivered: timedelta, expected: object) -> None:
    assert outcome(assess(order(OrderStatus.DELIVERED, delivered))) == expected


@pytest.mark.parametrize(
    ("eta_passed", "expected"),
    [
        pytest.param(OVERDUE_AFTER, NOT_DELIVERED, id="exactly-three-days-late"),
        pytest.param(
            OVERDUE_AFTER - timedelta(microseconds=1), Ineligibility.IN_TRANSIT, id="just-before"
        ),
    ],
)
def test_a_shipment_counts_as_not_delivered_three_days_after_its_eta(
    eta_passed: timedelta, expected: object
) -> None:
    shipments = [shipment(ShipmentStatus.IN_TRANSIT, eta_passed)]
    assert outcome(assess(order(OrderStatus.SHIPPED), shipments)) == expected


def test_one_lost_parcel_of_a_split_order_makes_it_refundable() -> None:
    shipments = [shipment(ShipmentStatus.DELIVERED, 5 * DAY), shipment(ShipmentStatus.LOST)]
    assert outcome(assess(order(OrderStatus.SHIPPED), shipments)) == NOT_DELIVERED


def test_a_delivered_parcel_is_never_overdue() -> None:
    # Its ETA passed long ago, but it arrived; the other parcel is still on time.
    shipments = [
        shipment(ShipmentStatus.DELIVERED, 10 * DAY),
        shipment(ShipmentStatus.IN_TRANSIT, -1 * DAY),
    ]
    assert outcome(assess(order(OrderStatus.SHIPPED), shipments)) == Ineligibility.IN_TRANSIT


def test_with_no_refunds_the_whole_total_is_refundable() -> None:
    result = assess(order(OrderStatus.DELIVERED, DAY))
    assert (result.eligible, result.refundable_remainder, result.currency) == (True, TOTAL, "INR")


def test_processing_and_succeeded_refunds_count_and_failed_ones_do_not() -> None:
    refunds = [
        refund(1_000_00, RefundStatus.SUCCEEDED),
        refund(500_00, RefundStatus.PROCESSING),
        refund(TOTAL, RefundStatus.FAILED),  # paid nothing
    ]
    result = assess(order(OrderStatus.DELIVERED, DAY), refunds=refunds)
    assert (result.eligible, result.refundable_remainder) == (True, TOTAL - 1_500_00)


@pytest.mark.parametrize("refunded", [TOTAL, TOTAL + 1], ids=["exactly", "more-than-the-total"])
def test_nothing_left_means_fully_refunded_and_never_negative(refunded: int) -> None:
    result = assess(
        order(OrderStatus.DELIVERED, DAY), refunds=[refund(refunded, RefundStatus.SUCCEEDED)]
    )
    assert (result.reason, result.refund_reasons, result.refundable_remainder) == (
        Ineligibility.FULLY_REFUNDED,
        (),
        0,
    )


def test_the_order_state_is_reported_before_the_remainder() -> None:
    # Cancelled and fully refunded: the state is the more useful answer.
    result = assess(order(OrderStatus.CANCELLED), refunds=[refund(TOTAL, RefundStatus.SUCCEEDED)])
    assert (result.reason, result.refundable_remainder) == (Ineligibility.CANCELLED, 0)
