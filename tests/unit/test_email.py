"""The send_email arguments and the retry schedule, without a database."""

from datetime import timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from services.email import FIRST_RETRY, LONGEST_RETRY, MAX_ATTEMPTS, EmailRequest, retry_delay

ARGS = {"to": "asha@example.com", "subject": "Your refund", "body": "It is on its way."}


def test_the_agreed_delivery_values() -> None:
    assert (MAX_ATTEMPTS, FIRST_RETRY, LONGEST_RETRY) == (
        5,
        timedelta(seconds=30),
        timedelta(hours=1),
    )


@pytest.mark.parametrize(
    ("attempts", "delay"),
    [
        (1, timedelta(seconds=30)),
        (2, timedelta(minutes=1)),
        (3, timedelta(minutes=2)),
        (4, timedelta(minutes=4)),
        (7, timedelta(minutes=32)),
        (8, timedelta(hours=1)),  # 64 minutes, capped
        (30, timedelta(hours=1)),
    ],
)
def test_each_retry_waits_twice_as_long_up_to_an_hour(attempts: int, delay: timedelta) -> None:
    assert retry_delay(attempts) == delay


def test_valid_email_arguments_are_accepted() -> None:
    assert EmailRequest.model_validate(ARGS).model_dump() == ARGS


@pytest.mark.parametrize(
    "changed",
    [
        pytest.param({"subject": ""}, id="empty-subject"),
        pytest.param({"body": ""}, id="empty-body"),
        pytest.param({"subject": "x" * 201}, id="long-subject"),
        pytest.param({"body": "x" * 5001}, id="long-body"),
        pytest.param({"to": "a@"}, id="short-address"),
        # Only one recipient, chosen by `to`, and no sender to spoof.
        pytest.param({"cc": "someone@example.org"}, id="cc"),
        pytest.param({"from": "support@example.com"}, id="from"),
        pytest.param({"tenant_id": "00000000-0000-0000-0000-000000000001"}, id="tenant-id"),
    ],
)
def test_malformed_email_arguments_are_rejected(changed: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        EmailRequest.model_validate({**ARGS, **changed})
