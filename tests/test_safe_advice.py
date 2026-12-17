"""M7: the prompts must not ask for product doses, and must ask for safety advice.

These tests check what the model is told. They cannot prove that it obeys.
"""

import json

import pytest
from langchain_core.messages import AIMessage

from app.services import advisory_agent

PHONE = "+923001234567"


@pytest.fixture
def agent_prompt():
    return advisory_agent._build_system_prompt(PHONE, None)


@pytest.fixture
def photo_prompt(monkeypatch):
    prompts = []

    class Model:
        def invoke(self, messages):
            prompts.append(messages[0].content[1]["text"])
            return AIMessage(content="{}")

    monkeypatch.setattr(advisory_agent, "llm", Model())
    advisory_agent._diagnose_image("cGhvdG8=", "image/jpeg", "wheat")
    return prompts[0]


# ── Agent prompt ──────────────────────────────────────────────

def test_agent_is_not_asked_for_products_or_doses(agent_prompt):
    assert "Use product names and dosages" not in agent_prompt


@pytest.mark.parametrize(
    "rule",
    [
        "general treatment type",
        "Never give a dose",
        "fertiliser",
        "brand names or active ingredients",
        "Do not confirm or correct a dose",
        "earlier in this chat",
        "product label or an agricultural extension worker",
    ],
)
def test_agent_prompt_has_the_dose_rules(agent_prompt, rule):
    assert rule in agent_prompt


@pytest.mark.parametrize(
    "advice",
    ["gloves", "mask", "wind", "children and animals", "wash", "before harvest"],
)
def test_agent_prompt_has_the_safety_advice(agent_prompt, advice):
    assert advice in agent_prompt


def test_unclear_or_severe_cases_go_to_a_person(agent_prompt):
    assert "confidence is low or the disease is severe" in agent_prompt


# ── Photo prompt ──────────────────────────────────────────────

def test_photo_prompt_forbids_products_and_doses(photo_prompt):
    assert "Do not name products" in photo_prompt
    assert "doses" in photo_prompt


def test_photo_prompt_asks_for_no_guessed_numbers(photo_prompt):
    assert "affected_area_pct" not in photo_prompt
    assert "0.0-1.0" not in photo_prompt
    assert '"confidence": "low/medium/high"' in photo_prompt


# ── Chat history ──────────────────────────────────────────────

class FakeRedis:
    """Just enough of a Redis list for the chat history."""

    def __init__(self):
        self.lists = {}

    def lrange(self, key, start, end):
        return list(self.lists.get(key, []))

    def rpush(self, key, *values):
        self.lists.setdefault(key, []).extend(values)

    def pipeline(self):
        return self

    def ltrim(self, *args):
        pass

    def expire(self, *args):
        pass

    def execute(self):
        pass


@pytest.fixture
def redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(advisory_agent, "redis_client", fake)
    return fake


def test_chats_from_before_the_dose_rules_are_not_loaded(redis):
    redis.rpush(
        f"whatsapp:history:{PHONE}",
        json.dumps({"role": "ai", "content": "Spray 2 ml per litre. NDVI is 0.3."}),
    )
    assert advisory_agent.load_history(PHONE) == []


def test_new_chats_are_remembered(redis):
    advisory_agent.save_history(PHONE, "hello", "salaam")
    messages = advisory_agent.load_history(PHONE)
    assert [message.content for message in messages] == ["hello", "salaam"]
