"""The worker's background loop and the dev mailer, without a database."""

import asyncio
from typing import Any

import pytest
from structlog.testing import capture_logs

from db.models import EmailTemplate
from services.email import LoggingMailer, OutgoingEmail
from worker.jobs import every


def test_the_dev_mailer_logs_which_email_went_out_but_not_to_whom_or_what() -> None:
    email = OutgoingEmail(
        "a" * 64, "asha@example.com", EmailTemplate.MESSAGE, {"body": "Your refund is due."}
    )
    with capture_logs() as logs:
        asyncio.run(LoggingMailer().send(email))
    assert logs == [
        {
            "event": "email_sent",
            "idempotency_key": "a" * 64,
            "template": EmailTemplate.MESSAGE,
            "log_level": "info",
        }
    ]


def test_a_failing_job_is_logged_and_tried_again_next_round() -> None:
    calls: list[int] = []

    async def job() -> None:
        calls.append(len(calls))
        if len(calls) == 1:
            raise ConnectionError("database unreachable at 10.0.0.5")  # text not logged
        if len(calls) == 3:
            raise asyncio.CancelledError  # the worker stopping: ends the loop

    with capture_logs() as logs, pytest.raises(asyncio.CancelledError):
        asyncio.run(every(0, "reconcile", job))

    assert calls == [0, 1, 2]
    failed: list[dict[str, Any]] = [log for log in logs if log["event"] == "job_failed"]
    assert failed == [
        {
            "event": "job_failed",
            "job": "reconcile",
            "error": "ConnectionError",
            "log_level": "warning",
        }
    ]
