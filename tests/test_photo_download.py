"""C2: the WhatsApp token goes only to Meta, and downloads have a size limit."""

import base64

import httpx
import pytest

from app.core.config import settings
from app.services import advisory_agent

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
        advisory_agent.httpx,
        "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(fake.handle), **kw),
    )
    monkeypatch.setattr(settings, "WHATSAPP_TOKEN", "secret-token")
    return fake


def fetch(url):
    return advisory_agent._fetch_image_bytes(url, None, None)


def test_photo_is_downloaded_from_meta_with_the_token(web):
    assert fetch(GRAPH) == (base64.b64encode(b"photo").decode(), "image/png")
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
    assert advisory_agent._is_dead_link(error.value)  # not worth a retry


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
    assert advisory_agent._is_dead_link(error.value)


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
    with pytest.raises(advisory_agent.ImageRefused):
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
    assert advisory_agent._is_dead_link(error.value)


def test_photo_at_the_size_limit_is_accepted(web):
    web.answers[MEDIA] = httpx.Response(200, content=b"x" * 10 * 1024 * 1024)
    image, _ = fetch(GRAPH)
    assert len(base64.b64decode(image)) == 10 * 1024 * 1024
