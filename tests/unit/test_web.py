"""The demo page (ADR-0013): served without a token, locked down, and careful with its token.

There is no JavaScript test runner in this project, so the script's rules are checked in its
source: what it must never do is easy to name and to find.
"""

import re
from collections.abc import Iterator
from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.web import STATIC
from tests.support import make_settings

PAGE = (STATIC / "index.html").read_text()
SCRIPT = (STATIC / "app.js").read_text()
# The code without its // comments, which may name what the code avoids. ("https://" has no
# space before its slashes, so it is not taken for a comment.)
CODE = re.sub(r"(^|\s)//.*$", "", SCRIPT, flags=re.MULTILINE)


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    with TestClient(create_app(make_settings())) as client:
        yield client


@pytest.mark.parametrize(
    ("path", "name", "media_type"),
    [
        ("/", "index.html", "text/html; charset=utf-8"),
        ("/app.js", "app.js", "text/javascript; charset=utf-8"),
        ("/app.css", "app.css", "text/css; charset=utf-8"),
    ],
)
def test_the_page_and_its_files_need_no_token(
    client: TestClient, path: str, name: str, media_type: str
) -> None:
    response = client.get(path)
    assert response.status_code == 200
    assert response.text == (STATIC / name).read_text()
    assert response.headers["content-type"] == media_type
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.security
def test_the_page_runs_only_its_own_script_and_cannot_be_framed(client: TestClient) -> None:
    policy = dict(
        directive.split(" ", 1)
        for directive in client.get("/").headers["content-security-policy"].split("; ")
    )
    assert policy == {
        "default-src": "'none'",
        "script-src": "'self'",  # no 'unsafe-inline', no 'unsafe-eval', no other host
        "style-src": "'self'",
        "connect-src": "'self'",
        "base-uri": "'none'",
        "form-action": "'none'",  # forms never submit: the script sends everything with fetch()
        "frame-ancestors": "'none'",
    }
    assert client.get("/").headers["referrer-policy"] == "no-referrer"


@pytest.mark.parametrize("path", ["/index.html", "/static/app.js", "/app.py", "/web.py"])
def test_nothing_else_is_served(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 404


class Tags(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.script_text = ""
        self.in_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))
        self.in_script = tag == "script"

    def handle_endtag(self, tag: str) -> None:
        self.in_script = False

    def handle_data(self, data: str) -> None:
        if self.in_script:
            self.script_text += data


def parsed() -> Tags:
    tags = Tags()
    tags.feed(PAGE)
    return tags


@pytest.mark.security
def test_the_page_has_no_inline_code_and_loads_only_its_own_files() -> None:
    tags = parsed()
    assert tags.script_text.strip() == ""  # the policy would block it anyway
    sources = [attrs.get("src") or attrs.get("href") for _, attrs in tags.tags]
    assert [s for s in sources if s] == ["/app.css", "/app.js"]
    for tag, attrs in tags.tags:
        assert "style" not in attrs, tag
        assert not any(name.startswith("on") for name in attrs), tag  # no onclick= handlers


@pytest.mark.security
def test_a_form_without_its_script_would_never_put_the_password_in_a_url() -> None:
    forms = [attrs for tag, attrs in parsed().tags if tag == "form"]
    assert forms and all(attrs.get("method") == "post" for attrs in forms)
    passwords = [attrs for tag, attrs in parsed().tags if attrs.get("type") == "password"]
    assert [attrs.get("value") for attrs in passwords] == [None]  # never prefilled


@pytest.mark.security
@pytest.mark.parametrize(
    "forbidden",
    [
        r"\.innerHTML",
        r"\.outerHTML",
        r"insertAdjacentHTML",
        r"document\.write",
        r"\beval\(",
        r"new Function",
        r"localStorage",
        r"sessionStorage",
        r"document\.cookie",
        r"EventSource",  # cannot send the Authorization header (OD-4)
        r"[?&](access_)?token=",  # a token in a URL ends up in logs
        r"https?://",  # same origin only
    ],
)
def test_the_script_never(forbidden: str) -> None:
    assert not re.search(forbidden, CODE), forbidden


@pytest.mark.security
def test_the_script_sends_the_token_in_a_header_and_resumes_by_event_id() -> None:
    assert "Authorization: `Bearer ${state.token}`" in SCRIPT
    assert 'headers["Last-Event-ID"] = lastId' in SCRIPT
    assert '"Idempotency-Key": crypto.randomUUID()' in SCRIPT
    assert ".textContent =" in SCRIPT
