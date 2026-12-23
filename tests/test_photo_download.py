"""C2: the WhatsApp token goes only to Meta, and downloads have a size limit."""

from types import SimpleNamespace

import httpx
import pytest

from app.core.config import settings
from app.services import media

GRAPH = "https://graph.facebook.com/v25.0/123"
MEDIA = "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=1"


@pytest.fixture
def web(monkeypatch):
    """A fake internet. `answers` maps a URL to a response; `requests` logs calls."""

    class Web:
        answers = {
            GRAPH: httpx.Response(200, json={"url": MEDIA}),
            MEDIA: httpx.Response(
                200, content=b"photo", headers={"content-type": "image/png"}
            ),
        }
        requests = []

        def handle(self, request):
            self.requests.append(request)
            return self.answers.get(str(request.url), httpx.Response(200, json={}))

    fake = Web()
    fake.answers, fake.requests = dict(Web.answers), []
    real_client = httpx.Client
    monkeypatch.setattr(
        media.httpx,
        "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(fake.handle), **kw),
    )
    monkeypatch.setattr(settings, "WHATSAPP_TOKEN", "secret-token")
    return fake


def fetch(url):
    return media.fetch_photo(url)


def test_photo_is_downloaded_from_meta_with_the_token(web):
    assert fetch(GRAPH) == b"photo"
    assert [str(request.url) for request in web.requests] == [GRAPH, MEDIA]
    for request in web.requests:
        assert request.headers["Authorization"] == "Bearer secret-token"


BAD_HOSTS = [
    "http://127.0.0.1:8000/x?graph.facebook.com",
    "https://evil.test/graph.facebook.com",
    "https://graph.facebook.com.evil.test/1",
    "https://graph.facebook.com@evil.test/1",
    "https://evil-graph.facebook.com/1",
    "https://user:pass@graph.facebook.com/1",
    "https://graph.facebook.com:8443/1",
    "http://graph.facebook.com/v25.0/123",
    "http://redis:6379/",
    "https://example.test/photo.jpg",
    "file:///etc/passwd",
    "not a url",
]


@pytest.mark.parametrize("url", BAD_HOSTS)
def test_other_urls_are_refused_without_a_request(web, url):
    with pytest.raises(Exception) as error:
        fetch(url)
    assert web.requests == []
    assert media.is_dead_link(error.value)  # not worth a retry


@pytest.mark.parametrize(
    "second",
    [
        {"url": "https://evil.test/photo"},
        {"url": MEDIA.replace("https", "http")},
        {"url": "https://lookaside.fbsbx.com.evil.test/photo"},
        {"url": None},
        {},
    ],
)
def test_bad_download_url_from_the_lookup_is_refused(web, second):
    web.answers[GRAPH] = httpx.Response(200, json=second)
    with pytest.raises(Exception) as error:
        fetch(GRAPH)
    assert [str(request.url) for request in web.requests] == [GRAPH]
    assert media.is_dead_link(error.value)


@pytest.mark.parametrize("step", [GRAPH, MEDIA])
def test_redirects_are_not_followed(web, step):
    web.answers[step] = httpx.Response(302, headers={"location": "https://evil.test/"})
    with pytest.raises(httpx.HTTPStatusError):
        fetch(GRAPH)
    assert {request.url.host for request in web.requests} <= {
        "graph.facebook.com",
        "lookaside.fbsbx.com",
    }


def test_nothing_is_requested_without_a_token(web, monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_TOKEN", "")
    with pytest.raises(media.ImageRefused):
        fetch(GRAPH)
    assert web.requests == []


def test_large_photo_stops_early_even_without_a_content_length(web):
    sent = []

    def endless():
        for _ in range(100):
            sent.append(1)
            yield b"x" * 1024 * 1024

    web.answers[MEDIA] = httpx.Response(200, content=endless())
    with pytest.raises(Exception) as error:
        fetch(GRAPH)
    assert len(sent) == 11
    assert media.is_dead_link(error.value)


def test_photo_at_the_size_limit_is_accepted(web):
    web.answers[MEDIA] = httpx.Response(200, content=b"x" * 10 * 1024 * 1024)
    assert len(fetch(GRAPH)) == 10 * 1024 * 1024


def test_a_download_that_takes_too_long_stops_and_is_worth_a_retry(web, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(media, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    def slow():
        for _ in range(100):
            clock[0] += 9        # each step alone is inside httpx's own limit
            yield b"x"

    web.answers[MEDIA] = httpx.Response(200, content=slow())
    with pytest.raises(httpx.ReadTimeout) as error:
        fetch(GRAPH)
    assert clock[0] == 27
    assert not media.is_dead_link(error.value)
