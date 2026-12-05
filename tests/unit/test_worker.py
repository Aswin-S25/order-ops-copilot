"""Reading a job off the stream: anything malformed is dropped, never a crash."""

import uuid

import pytest

from worker.worker import Job, parse_job

TENANT, RUN = uuid.UUID(int=1), uuid.UUID(int=2)


def test_a_job_names_its_tenant_and_run() -> None:
    fields = {b"tenant_id": str(TENANT).encode(), b"run_id": str(RUN).encode()}
    assert parse_job(fields) == Job(TENANT, RUN)


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({b"run_id": str(RUN).encode()}, id="no-tenant"),
        pytest.param({b"tenant_id": str(TENANT).encode()}, id="no-run"),
        pytest.param({b"tenant_id": b"alpha", b"run_id": str(RUN).encode()}, id="not-a-uuid"),
        pytest.param({b"tenant_id": str(TENANT).encode(), b"run_id": b"\xff\xfe"}, id="not-utf8"),
        pytest.param({}, id="empty"),
    ],
)
def test_a_malformed_job_is_none(fields: dict[bytes, bytes]) -> None:
    assert parse_job(fields) is None
