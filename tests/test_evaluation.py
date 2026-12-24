"""The evaluation script, with a fake Gemini. The real one is only for people to run."""

import importlib.util
import json
from pathlib import Path

import pytest
from langchain_core.exceptions import ModelAPIError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import sync_db
from app.core.config import settings
from app.core.time import utcnow
from app.models.agent_run import AgentRun
from app.services import usage
from app.services.agent import memory
from fakes import RUST, image_bytes

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("evaluate_agent", ROOT / "scripts/evaluate_agent.py")
evaluate_agent = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(evaluate_agent)

PHOTO = {"id": "rust", "photo": "rust.jpg", "crop": "wheat", "expected_problem": ["yellow rust"],
         "expected_severity": "moderate", "labelled_by": "An expert"}
QUESTION = {"id": "q", "question": "How much?", "reply_has_one_of": ["extension worker"]}


@pytest.fixture
def run(tmp_path, monkeypatch, capsys, engine, gemini):
    """Runs the script on these cases. Returns its exit code, its output and the results."""
    monkeypatch.delenv("CI", raising=False)
    folder = tmp_path / "cases"
    folder.mkdir()
    (folder / "rust.jpg").write_bytes(image_bytes())
    (folder / "text.jpg").write_text("not a photo")

    def _run(*cases, answer="yes", arguments=()):
        lines = [case if isinstance(case, str) else json.dumps(case) for case in cases]
        (folder / "cases.jsonl").write_text("\n".join(lines), encoding="utf-8")

        def typed(prompt):
            print(prompt)
            if answer is None:
                raise EOFError
            return answer

        monkeypatch.setattr("builtins.input", typed)
        code = evaluate_agent.main([str(folder / "cases.jsonl"), *arguments])
        results = [
            json.loads(line)
            for file in folder.glob("results-*.jsonl")
            for line in file.read_text(encoding="utf-8").splitlines()
        ]
        return code, capsys.readouterr().out, results

    return _run


def calls(gemini):
    return len(gemini.photo_calls) + len(gemini.agent_calls)


# ── Before it starts ──────────────────────────────────────────

@pytest.mark.parametrize("answer", ["", "no", "y", None])
def test_nothing_is_called_without_a_yes(run, gemini, answer):
    code, output, results = run(PHOTO, QUESTION, answer=answer)
    assert code == 1 and calls(gemini) == 0 and results == []
    assert "about 3 Gemini calls, and at most 16" in output
    assert "1000 calls are left today" in output


def test_it_does_not_run_in_ci(run, gemini, monkeypatch):
    monkeypatch.setenv("CI", "true")
    assert run(QUESTION)[0] == 2 and calls(gemini) == 0
    workflows = (ROOT / ".github/workflows").glob("*.yml")
    assert all("evaluate_agent" not in file.read_text(encoding="utf-8") for file in workflows)


@pytest.mark.parametrize("bad, reason", [
    ({"id": "a"}, "needs a question or a photo"),
    ({**QUESTION, "expected_problem": []}, "need a photo"),
    ({**PHOTO, "labelled_by": " "}, "labelled_by"),
    ({**PHOTO, "photo": "gone.jpg"}, "cannot be read"),
    ({**PHOTO, "photo": "text.jpg"}, "JPEG"),
    ({**PHOTO, "crop": "gold"}, "crop"),
    ({**PHOTO, "expected_problem": ["؟"]}, "without letters"),
    ({**QUESTION, "typo": 1}, "typo"),
    ("{not json", "line 2"),
    (QUESTION, "used twice"),
])
def test_mistakes_in_the_file_are_found_before_any_call(run, gemini, bad, reason):
    code, output, _ = run(QUESTION, bad)
    assert code == 2 and "line 2" in output and reason in output
    assert calls(gemini) == 0


def test_an_empty_file_is_refused(run):
    assert run("")[0] == 2


def test_the_example_file_is_valid():
    cases, mistakes = evaluate_agent.read_cases(ROOT / "evaluation/questions.example.jsonl")
    assert mistakes == [] and len(cases) == 5


# ── Running ───────────────────────────────────────────────────

def test_photos_and_replies_are_judged(run, gemini, engine, worker_redis):
    gemini.replies = ["It is rust.", "Ask an extension worker."]
    code, output, results = run(PHOTO, QUESTION)
    assert code == 0
    photo, question = results
    assert (photo["problem"], photo["severity_right"], photo["calls"]) == ("right", True, 2)
    assert (question["reply_right"], question["reply"]) == (True, "Ask an extension worker.")
    assert "Problem in the photo right: 1 of 1 (100%)" in output
    assert "Forbidden content that got through: 0" in output

    # Counted in the real daily limit, but nothing in the real database or chats.
    assert worker_redis.get(usage.total_key(utcnow())) == "3"
    assert not [key for key in worker_redis.values if "history" in key]
    assert sync_db.engine is engine
    with Session(engine) as db:
        assert db.scalars(select(AgentRun)).all() == []


@pytest.mark.parametrize("expected, diagnosis, verdict", [
    (["yellow rust"], {"disease_name": "Yellow (stripe) rust"}, "wrong"),
    (["yellow rust", "stripe rust"], {"disease_name": "Stripe rust (Puccinia)"}, "right"),
    (["rust"], {"disease_name": "Crusted leaves"}, "wrong"),
    (["yellow rust"], {"disease_name": "unidentified problem"}, "unsure"),
    (["yellow rust"], {"has_disease": False, "disease_name": None}, "missed"),
    ([], {"has_disease": False, "disease_name": None}, "right"),
    ([], {}, "false alarm"),
    (["yellow rust"], None, "no diagnosis"),
])
def test_the_verdict_on_a_photo(expected, diagnosis, verdict):
    diagnosis = None if diagnosis is None else {**RUST, **diagnosis}
    assert evaluate_agent.judge_problem(expected, diagnosis) == verdict


def test_a_blocked_reply_is_shown(run, gemini):
    gemini.replies = ["Use 5 ml.", "Use 5 ml."]
    _, output, [result] = run(QUESTION)
    assert result["outcome"] == "blocked" and result["forbidden"] is None
    assert "blocked 1" in output


def test_a_temporary_error_does_not_stop_the_rest(run, gemini):
    gemini.replies = [ModelAPIError("busy"), "Ask an extension worker."]
    code, _, results = run({**QUESTION, "id": "a"}, {**QUESTION, "id": "b"})
    assert code == 0
    assert [r["error"] for r in results] == ["ModelAPIError", None]


def test_it_stops_at_the_daily_limit(run, gemini, monkeypatch):
    monkeypatch.setattr(settings, "GEMINI_DAILY_CALLS_TOTAL", 1)
    _, output, results = run({**QUESTION, "id": "a"}, {**QUESTION, "id": "b"})
    assert len(results) == 1 and "daily limit" in output


def test_only_the_first_cases(run):
    _, _, results = run({**QUESTION, "id": "a"}, {**QUESTION, "id": "b"}, arguments=["--first", "1"])
    assert [r["id"] for r in results] == ["a"]


def test_everything_is_put_back_after_an_error(run, engine, monkeypatch):
    before = memory.load_history

    def broken(*args):
        raise RuntimeError("broken")

    monkeypatch.setattr(evaluate_agent, "run_case", broken)
    assert run(QUESTION)[0] == 1
    assert sync_db.engine is engine and memory.load_history is before


def test_photos_and_results_stay_out_of_git_and_the_image():
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").split()
    assert "evaluation/*" in ignored and "!evaluation/*.example.jsonl" in ignored
    assert "evaluation" in (ROOT / ".dockerignore").read_text(encoding="utf-8").split()
