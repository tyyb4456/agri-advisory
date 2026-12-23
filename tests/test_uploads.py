"""M9, m8: only real photos are accepted, and uploads are read in chunks with a limit."""

import base64

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from app.models.advisory import AdvisoryRequest
from app.models.farmer import Farmer
from app.services import advisory_agent
from app.tasks import advisory_tasks
from fakes import FakeQueue, image_bytes

PHONE = "+923001234567"
SCAN = "/api/v1/detections/scan"
MB = 1024 * 1024


@pytest.fixture
def farmer(engine):
    with Session(engine) as db:
        db.add(Farmer(phone_number=PHONE, name="Test Farmer"))
        db.commit()


@pytest.fixture
def queue(monkeypatch):
    return FakeQueue().replace(monkeypatch, advisory_tasks.process_advisory_request)


def scan(client, content, media_type="image/jpeg", phone=PHONE):
    return client.post(
        SCAN,
        data={"farmer_phone": phone},
        files={"image": ("leaf.jpg", content, media_type)},
    )


def rows(engine):
    with Session(engine) as db:
        return db.execute(select(AdvisoryRequest)).scalars().all()


# ── Web uploads ───────────────────────────────────────────────

@pytest.mark.parametrize(
    "content",
    [
        b"This is not a photo. " * 120,            # 2,500 bytes of text
        b"\xff\xd8\xff\xe0" + b"\x00" * 3000,      # starts like a JPEG, is not one
        image_bytes("GIF"),                        # a real image, not a type we take
        image_bytes("JPEG", size=(10, 10)),        # too small to see anything
    ],
)
def test_files_that_are_not_usable_photos_are_refused(client, engine, farmer, queue, portal_on, content):
    response = scan(client, content)
    assert response.status_code == 422
    assert rows(engine) == []
    assert queue.jobs == []


@pytest.mark.parametrize("fmt, media_type", [("JPEG", "image/jpeg"), ("PNG", "image/png"), ("WEBP", "image/webp")])
def test_real_photos_are_accepted(client, engine, farmer, queue, portal_on, fmt, media_type):
    response = scan(client, image_bytes(fmt))
    assert response.status_code == 200
    [row] = rows(engine)
    assert row.image_media_type == media_type
    assert len(queue.jobs) == 1


def test_the_type_comes_from_the_file_not_the_label(client, engine, farmer, queue, portal_on):
    response = scan(client, image_bytes("PNG"), media_type="image/jpeg")
    assert response.status_code == 200
    assert rows(engine)[0].image_media_type == "image/png"


def test_an_unknown_phone_is_refused_before_the_photo_is_kept(client, engine, queue, portal_on):
    assert scan(client, image_bytes("JPEG")).status_code == 404
    assert rows(engine) == []


def test_a_bad_phone_is_refused(client, engine, farmer, queue, portal_on):
    assert scan(client, image_bytes("JPEG"), phone="x" * 40).status_code == 422


def test_a_large_upload_is_read_in_chunks_and_stops_at_the_limit(
    client, engine, farmer, queue, portal_on, monkeypatch
):
    reads = []
    real_read = UploadFile.read

    async def counting_read(self, size=-1):
        data = await real_read(self, size)
        reads.append((size, len(data)))
        return data

    monkeypatch.setattr(UploadFile, "read", counting_read)
    response = scan(client, b"\xff\xd8\xff" + b"\x00" * (12 * MB))

    assert response.status_code == 413
    assert all(size != -1 and 0 < size <= MB for size, _ in reads)
    assert sum(length for _, length in reads) <= 10 * MB + MB
    assert rows(engine) == []


def test_a_photo_at_the_limit_is_accepted(client, engine, farmer, queue, portal_on):
    # A real JPEG followed by padding, exactly 10 MB in all.
    photo = image_bytes("JPEG")
    content = photo + b"\x00" * (10 * MB - len(photo))
    assert scan(client, content).status_code == 200


# ── WhatsApp photos ───────────────────────────────────────────

@pytest.fixture
def diagnosed(monkeypatch, engine):
    calls = []

    def fake_diagnose(image_b64, media_type, crop_type):
        calls.append(media_type)
        return '{"has_disease": false}'

    monkeypatch.setattr(advisory_agent, "_diagnose_image", fake_diagnose)
    return calls


def photo_tool(content):
    b64 = base64.b64encode(content).decode()
    tools = advisory_agent._build_tools(
        PHONE, None, b64, "image/jpeg", None, None, lambda: None
    )
    return {tool.name: tool for tool in tools}["analyze_crop_photo"]


def test_a_file_that_is_not_a_photo_never_reaches_the_model(diagnosed):
    reply = photo_tool(b"not a photo at all" * 100).invoke({})
    assert diagnosed == []
    assert "not a photo" in reply.lower()


def test_a_real_photo_reaches_the_model_with_its_real_type(diagnosed):
    photo_tool(image_bytes("PNG")).invoke({})
    assert diagnosed == ["image/png"]
