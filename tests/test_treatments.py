"""M7: a dose reaches a farmer only from a row that an expert has approved."""

import json
import uuid
from datetime import date

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import Settings, settings
from app.core.time import utcnow
from app.models.farmer import Farmer
from app.models.field import Field
from app.models.treatment import Treatment
from app.models.user import UserRole
from app.services.agent import memory, runner, treatments
from app.services.agent.safety import SAFE_REPLY
from fakes import RUST, image_bytes, login_headers

URL = "/api/v1/treatments"
PHONE = "+923001234567"
HEADER = "crop,problem,aliases,product,dose_ur,dose_en,waiting_days,source,source_date"
# Invented for the tests, and not a real recommendation.
ROW = "wheat,Yellow rust,stripe rust; zard kungi,Testazole,۹۹ ٹیسٹ,99 test units,21,Test book,2026-01-15"


@pytest.fixture
def admin(engine):
    return login_headers(engine, UserRole.admin)


@pytest.fixture
def worker(engine):
    return login_headers(engine, UserRole.extension_worker)


def send(client, headers, *lines, data=None):
    data = data if data is not None else "\n".join(lines).encode()
    return client.post(f"{URL}/import", headers=headers, files={"file": ("t.csv", data, "text/csv")})


def rows(client, headers, query=""):
    return client.get(f"{URL}/{query}", headers=headers).json()


def approve(client, headers, row, reviewer="Dr. Test, agronomist"):
    return client.post(f"{URL}/{row['id']}/approve", headers=headers, json={"reviewer": reviewer})


# ── Import and review ─────────────────────────────────────────

def test_the_table_starts_empty_and_the_setting_is_off(client, admin):
    assert rows(client, admin) == []
    assert Settings.model_fields["APPROVED_DOSES_ENABLED"].default is False


def test_imported_rows_are_drafts(client, admin):
    # Excel adds a byte order mark.
    answer = send(client, admin, data=("\ufeff" + HEADER + "\r\n" + ROW + "\r\n").encode())
    assert (answer.status_code, answer.json()) == (201, {"imported": 1, "skipped": 0})
    [row] = rows(client, admin)
    assert (row["status"], row["problem"], row["reviewer"]) == ("draft", "yellow rust", None)
    assert row["aliases"] == ["stripe rust", "zard kungi"]
    assert send(client, admin, HEADER, ROW).json() == {"imported": 0, "skipped": 1}


@pytest.mark.parametrize("lines, word", [
    ([HEADER], "no rows"),
    ([""], "first line"),
    (["crop,problem", "wheat,rust"], "first line"),
    ([HEADER, ROW, ROW.replace("wheat", "other", 1)], "line 3, crop"),
    ([HEADER, ROW.replace(",21,", ",,")], "line 2, waiting_days"),
    ([HEADER, ROW.replace("Test book", " ")], "line 2, source"),
    ([HEADER, ROW.replace("2026-01-15", "2999-01-01")], "future"),
    ([HEADER, ROW.replace("99 test units", "x" * 301)], "line 2, dose_en"),
    ([HEADER, ROW + ",extra"], "number of columns"),
    ([HEADER, "wheat,rust"], "number of columns"),
])
def test_one_bad_line_stops_the_whole_file(client, admin, engine, lines, word):
    answer = send(client, admin, *lines)
    assert answer.status_code == 422 and word in str(answer.json()["detail"])
    assert rows(client, admin) == []


@pytest.mark.parametrize("data, status", [
    (b"\xff\xfe\x00", 422), (b"x" * (1024 * 1024 + 1), 413), (b"", 422),
])
def test_files_that_are_not_csv(client, admin, data, status):
    assert send(client, admin, data=data).status_code == status


def test_an_approval_records_who_and_when(client, admin, worker):
    send(client, admin, HEADER, ROW)
    [row] = rows(client, worker)
    done = approve(client, admin, row).json()
    assert (done["status"], done["reviewer"]) == ("approved", "Dr. Test, agronomist")
    assert done["approved_by"] == done["imported_by"] and done["approved_at"]
    assert (done["source"], done["source_date"]) == ("Test book", "2026-01-15")
    assert approve(client, admin, row).status_code == 409
    assert [r["id"] for r in rows(client, worker, "?status=approved&crop=wheat")] == [row["id"]]
    assert rows(client, worker, "?status=draft") == []


def test_an_approval_needs_a_reviewer(client, admin):
    send(client, admin, HEADER, ROW)
    [row] = rows(client, admin)
    assert approve(client, admin, row, reviewer="  ").status_code == 422
    assert client.post(f"{URL}/{row['id']}/approve", headers=admin).status_code == 422
    assert rows(client, admin)[0]["status"] == "draft"


def test_a_retired_row_cannot_come_back(client, admin):
    send(client, admin, HEADER, ROW)
    [row] = rows(client, admin)
    approve(client, admin, row)
    assert client.post(f"{URL}/{row['id']}/retire", headers=admin).json()["status"] == "retired"
    assert approve(client, admin, row).status_code == 409
    assert client.post(f"{URL}/{row['id']}/retire", headers=admin).status_code == 409


def test_only_one_dose_is_approved_for_the_same_thing(client, admin):
    send(client, admin, HEADER, ROW, ROW.replace("99 test units", "11 test units"))
    first, second = rows(client, admin)
    assert approve(client, admin, first).status_code == 200
    assert approve(client, admin, second).status_code == 409
    client.post(f"{URL}/{first['id']}/retire", headers=admin)
    assert approve(client, admin, second).status_code == 200


def test_extension_workers_only_read(client, admin, worker):
    send(client, admin, HEADER, ROW)
    [row] = rows(client, admin)
    assert send(client, worker, HEADER, ROW).status_code == 403
    assert approve(client, worker, row).status_code == 403
    assert client.post(f"{URL}/{row['id']}/retire", headers=worker).status_code == 403


@pytest.mark.parametrize("which, status", [("nonsense", 422), (uuid.uuid4(), 404)])
def test_unknown_rows(client, admin, which, status):
    assert approve(client, admin, {"id": which}).status_code == status
    assert client.post(f"{URL}/{which}/retire", headers=admin).status_code == status


def test_the_database_refuses_an_approval_without_a_reviewer(engine):
    with Session(engine) as db:
        db.add(make(reviewer=None))
        with pytest.raises(IntegrityError):
            db.commit()


# ── What the agent does with it ───────────────────────────────

def make(**values):
    return Treatment(**{
        "crop": "wheat", "problem": "yellow rust", "aliases": ["stripe rust"],
        "product": "Testazole", "dose_ur": "۹۹ ملی لیٹر", "dose_en": "99 ml per acre",
        "waiting_days": 21, "source": "Test book", "source_date": date(2026, 1, 15),
        "status": "approved", "reviewer": "Dr. Test", "approved_at": utcnow(), **values,
    })


@pytest.fixture
def table(engine, monkeypatch):
    monkeypatch.setattr(settings, "APPROVED_DOSES_ENABLED", True)
    with Session(engine) as db:
        db.add(Farmer(phone_number=PHONE, name="Ali", district="Lahore"))
        db.flush()
        db.add(Field(farmer_phone=PHONE, name="Main Field", crop_type="wheat"))
        db.commit()

    def _table(*new):
        with Session(engine) as db:
            db.add_all(new)
            db.commit()

    return _table


@pytest.fixture
def history(monkeypatch):
    saved = []
    monkeypatch.setattr(memory, "save_history", lambda phone, human, ai: saved.append(ai))
    return saved


@pytest.fixture
def ask(gemini, history):
    count = [0]

    def _ask(*replies, photo=False, text="What can I do?"):
        import base64

        count[0] += 1
        gemini.replies = list(replies)
        return runner.run_agent_turn(
            phone=PHONE, request_key=f"k{count[0]}", text=text,
            image_b64=base64.b64encode(image_bytes()).decode() if photo else None,
        )

    return _ask


def test_an_approved_dose_is_put_in_by_code(table, ask, gemini, history):
    table(make())
    reply = ask("It is yellow rust.\n[[TREATMENT 1]]\nWear gloves.", photo=True)
    assert "99 ml per acre" in reply and "۹۹ ملی لیٹر" in reply
    assert "Testazole" in reply and "21 days" in reply and "Test book (2026-01-15)" in reply
    assert reply.startswith("It is yellow rust.") and reply.endswith("Wear gloves.")
    # The model never saw the product or the dose, and the history does not keep them.
    assert gemini.turn()["approved_treatments"] == [
        {"number": 1, "problem": "yellow rust", "other_names": ["stripe rust"]}
    ]
    assert "Testazole" not in str(gemini.agent_calls) and "99 ml" not in str(gemini.agent_calls)
    assert history == ["It is yellow rust.\n[approved treatment shown]\nWear gloves."]


@pytest.mark.parametrize("row", [
    dict(status="draft", reviewer=None, approved_at=None), dict(status="retired"), dict(crop="cotton"),
    dict(problem="aphids", aliases=[]), dict(problem="black yellow rust", aliases=None),
])
def test_other_rows_are_never_used_for_a_photo(table, ask, gemini, row):
    table(make(**row))
    reply = ask("Rust. [[TREATMENT 1]] Ask an expert.", photo=True)
    assert "approved_treatments" not in gemini.turn()
    assert reply == "Rust.  Ask an expert."


def test_the_diagnosis_may_use_another_name(table, ask, gemini):
    table(make(problem="stripe rust", aliases=["yellow rust"]))
    gemini.diagnoses = [{**RUST, "disease_name": "Yellow Rust (Puccinia)"}]
    assert "99 ml" in ask("[[TREATMENT 1]]", photo=True)


@pytest.mark.parametrize("diagnosis", [
    {**RUST, "confidence": "low"}, {**RUST, "has_disease": False}, "not json",
])
def test_an_unsure_diagnosis_gives_no_dose(table, ask, gemini, diagnosis):
    table(make())
    gemini.diagnoses = [diagnosis, diagnosis]
    assert ask("Not sure. [[TREATMENT 1]]", photo=True) == "Not sure."


def test_the_setting_off_gives_no_dose(table, ask, gemini, monkeypatch):
    table(make())
    monkeypatch.setattr(settings, "APPROVED_DOSES_ENABLED", False)
    assert ask("Ask an expert. [[TREATMENT 1]]") == "Ask an expert."
    assert "approved_treatments" not in gemini.turn()


def test_a_dose_the_model_writes_itself_is_still_refused(table, ask):
    """Even the approved one: only code may write it."""
    table(make())
    bad = "[[TREATMENT 1]] Use Testazole, 99 ml per acre."
    assert ask(bad, bad) == SAFE_REPLY
    assert "99 ml" in ask(bad, "Use this: [[TREATMENT 1]]")


def test_wrong_numbers_and_repeats_are_left_out(table, ask):
    table(make())
    reply = ask("A [[TREATMENT 7]] [[TREATMENT]] [[treatment 1]] [[TREATMENT 1]] B")
    assert reply.count("99 ml per acre") == 1 and "[[" not in reply


def test_a_long_reply_is_cut_but_never_the_dose(table, ask):
    table(make())
    reply = ask("word " * 1500 + "[[TREATMENT 1]]")
    assert len(reply) <= treatments.MAX_REPLY
    assert reply.endswith("Source: Test book (2026-01-15)") and "99 ml per acre" in reply


def test_no_product_or_dose_is_written_in_the_code_or_the_migration(engine):
    """The table is filled by people."""
    with Session(engine) as db:
        assert db.scalars(select(Treatment)).all() == []


def test_the_turn_stays_valid_json(table, ask, gemini):
    table(make(problem='ru"st', aliases=["line\u2028break"]))
    ask("ok")
    json.loads([m for m in gemini.agent_calls[-1] if m.type == "human"][-1].content)
