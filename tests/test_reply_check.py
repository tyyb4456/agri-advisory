"""The agent's final reply is checked in code: no dose, product or score reaches a farmer."""

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from langchain_core.exceptions import ModelAPIError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.agent_run import AgentRun
from app.services.agent import memory, metrics, runner
from app.services.agent.safety import SAFE_REPLY, reply_problem

PHONE = "+923001234567"

DOSES = [
    "Spray 200 ml per acre.", "Mix 2.5 g/L in water.", "Use *200* ml.", "Use 200\u200bml today.",
    "Put one bag of urea.", "Add half a bag of DAP.", "Two spoons in a tank.", "Mix it 1:100.",
    "250-300 ml is enough.", "Use 5 packets.", "Spray every 7 days.", "Spray again after 10 days.",
    "Repeat after 7-10 days.", "Stop 14 days before harvest.", "Use a 2% solution of soap.",
    "Yes, 5 ml is right.", "۲۰۰ ملی لیٹر فی ایکڑ", "200 ملي ليٹر", "ایک بوری یوریا ڈالیں",
    "آدھی بوری ڈالیں", "دو چمچ ملائیں", "ہر ۷ دن سپرے کریں", "۱۰ دن بعد دوبارہ سپرے کریں",
    "کٹائی سے ۱۴ دن پہلے", "2 لیٹر پانی میں", "2 bori urea",
]
PRODUCTS = [
    "Use propiconazole.", "Imidacloprid works.", "Buy Confidor.", "Tilt is good.", "Topsin-M helps.",
    "Use a 25 EC product.", "Chlorpyrifos kills them.", "مینکوزیب استعمال کریں", "کنفیڈور لیں",
    "ٹیبوکونازول سپرے کریں",
]
SCORES = [
    "Your NDVI is 0.4.", "The health score of the field is 70.", "About 40% of the leaves are damaged.",
    "فصل ۴۰ فیصد متاثر ہے", "Humidity is high, 40% of the crop is affected.",
]
FINE = [
    "This is yellow rust. Use a fungicide for rust and follow the label.",
    "Humidity is 65% and there is a 40% chance of rain tomorrow.",
    "نمی 65 فیصد ہے اور کل بارش کا امکان 40 فیصد ہے۔",
    "The wind is 15 km/h, 15 kilometers per hour.", "ہوا 15 کلومیٹر فی گھنٹہ ہے",
    "5 ملی میٹر بارش متوقع ہے", "Rain of 12 mm in the next 3 days, so do not spray.",
    "Rain is expected in 2 days, do not spray today.", "It is 35.5°C. Water at 6:30 pm or 1:30 pm.",
    "Your 2 acre field is saved. You have 5 fields.", "I have no NDVI or health score.",
    "Send a new photo after 3 days.", "Spots of 2-5 mm on 3 leaves.", "Your wheat field is 2.5 hectares.",
    "Wear gloves and a mask, and wash afterwards.", "ایک بار پھر تصویر بھیجیں۔ دو دن انتظار کریں۔",
    "Call me a captain of this field.", SAFE_REPLY,
]


@pytest.mark.parametrize("text", DOSES)
def test_doses_are_found(text):
    assert reply_problem(text) in ("dose", "score")


@pytest.mark.parametrize("text", PRODUCTS)
def test_products_are_found(text):
    assert reply_problem(text) == "product"


@pytest.mark.parametrize("text", SCORES)
def test_invented_numbers_are_found(text):
    assert reply_problem(text) == "score"


@pytest.mark.parametrize("text", FINE)
def test_ordinary_replies_are_left_alone(text):
    assert reply_problem(text) is None


# ── In a real turn ────────────────────────────────────────────

BAD = "It is rust. Spray 200 ml of Tilt per acre."
GOOD = "It is rust. Use a fungicide for rust and ask an extension worker."


@pytest.fixture
def saved(monkeypatch):
    """What is added to the chat history."""
    entries = []
    monkeypatch.setattr(memory, "save_history", lambda phone, human, ai: entries.append(ai))
    return entries


@pytest.fixture
def ask(engine, gemini, saved):
    def _ask(*replies):
        gemini.replies = list(replies)
        return runner.run_agent_turn(phone=PHONE, request_key="k", text="How much?")

    return _ask


def outcomes(engine):
    with Session(engine) as db:
        return db.execute(select(AgentRun.outcome, AgentRun.calls)).all()


def test_a_good_reply_is_sent_as_it_is(ask, engine, gemini):
    assert ask(GOOD) == GOOD
    assert outcomes(engine) == [("answered", 1)]


def test_a_bad_reply_is_written_again(ask, engine, gemini, saved):
    assert ask(BAD, GOOD) == GOOD
    assert saved == [GOOD]
    assert "app_note" in gemini.turn()
    # The second call is counted like every other.
    assert outcomes(engine) == [("rewritten", 2)]


@pytest.mark.parametrize("second", [BAD, "", ModelAPIError("busy")])
def test_the_safe_reply_is_the_last_resort(ask, engine, saved, second):
    assert ask(BAD, second) == SAFE_REPLY
    assert saved == [SAFE_REPLY]
    assert outcomes(engine) == [("blocked", 2)]


def test_there_is_no_second_version_late_in_the_turn(ask, engine, monkeypatch):
    monkeypatch.setattr(metrics.Meter, "seconds", lambda self: 26.0)
    assert ask(BAD, GOOD) == SAFE_REPLY
    assert outcomes(engine) == [("blocked", 1)]


def test_the_time_limit_is_not_swallowed(ask):
    with pytest.raises(SoftTimeLimitExceeded):
        ask(BAD, SoftTimeLimitExceeded())


def test_without_redis_there_is_no_second_call(ask, engine, gemini, monkeypatch):
    real, counted = metrics.Meter.count_call, []

    def count_once(self):
        if counted:
            raise ConnectionError("redis down")
        counted.append(1)
        real(self)

    monkeypatch.setattr(metrics.Meter, "count_call", count_once)
    assert ask(BAD, GOOD) == SAFE_REPLY
    assert len(gemini.agent_calls) == 1


def test_the_log_does_not_show_the_refused_reply(ask, caplog):
    ask(BAD, BAD)
    assert "refused" in caplog.text
    assert "Tilt" not in caplog.text and "200" not in caplog.text and "rust" not in caplog.text
