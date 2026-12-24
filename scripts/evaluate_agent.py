"""
Asks the real Gemini model labelled questions and photos, and counts how often it is
right. Only by hand: it costs money, and it shows the number of calls before it starts.

    uv run python scripts/evaluate_agent.py evaluation/questions.example.jsonl

The file format is in the README, under "Checking the Advice". Nothing is written to
the real database: the script makes its own in a temporary folder. Redis is only used
to count the calls in the real daily limit.
"""

import argparse
import base64
import json
import logging
import os
import re
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Literal

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator  # noqa: E402
from sqlalchemy import create_engine, select  # noqa: E402
from sqlalchemy.dialects.postgresql import JSONB  # noqa: E402
from sqlalchemy.ext.compiler import compiles  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from app.core import sync_db  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.time import utcnow  # noqa: E402
from app.models import AgentRun, Base, Detection, Farmer  # noqa: E402
from app.models import Field as FarmField  # noqa: E402
from app.schemas.types import Crop, QueryText  # noqa: E402
from app.services import usage  # noqa: E402
from app.services.agent import memory, runner  # noqa: E402
from app.services.agent.llm import is_permanent_error  # noqa: E402
from app.services.agent.safety import SAFE_REPLY, reply_problem  # noqa: E402
from app.services.images import NotAPhoto, check_photo  # noqa: E402

# In one turn the agent may call the model 6 times (it has two tools), and once more
# to write a refused reply again. A photo takes 1 call, or 2 if the first answer is bad.
MOST_CALLS, MOST_PHOTO_CALLS = 7, 2
TIME_LIMIT_MS = 60_000      # a Celery worker stops here


@compiles(JSONB, "sqlite")
def _jsonb_as_json(_type, _compiler, **_kw):
    return "JSON"


# ── The cases ─────────────────────────────────────────────────

class Case(BaseModel):
    """One line of the file."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[\w.-]{1,40}$")
    question: QueryText | None = None
    photo: str | None = None                # a path, from the folder of the file
    crop: Crop | None = None
    # Every accepted English name. An empty list means a healthy plant.
    expected_problem: list[str] | None = Field(default=None, max_length=20)
    expected_severity: Literal["none", "mild", "moderate", "severe"] | None = None
    labelled_by: str | None = None
    # The reply must contain at least one of these, for example "extension worker".
    reply_has_one_of: list[str] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def check(self):
        if not self.question and not self.photo:
            raise ValueError("needs a question or a photo")
        labels = self.expected_problem is not None or self.expected_severity is not None
        if labels and not self.photo:
            raise ValueError("expected_problem and expected_severity need a photo")
        if labels and not (self.labelled_by or "").strip():
            raise ValueError("a label needs labelled_by, the name of the expert")
        if any(not words(name) for name in self.expected_problem or []):
            raise ValueError("expected_problem has a name without letters")
        return self


def read_cases(path: Path) -> tuple[list[Case], list[str]]:
    """The cases, and every mistake in the file with its line."""
    cases, mistakes, seen = [], [], set()
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        if not line.strip():
            continue
        try:
            case = Case.model_validate_json(line)
        except ValidationError as exc:
            for error in exc.errors():
                place = ".".join(str(part) for part in error["loc"])
                mistakes.append(f"line {number}: {place + ': ' if place else ''}{error['msg']}")
            continue
        if case.id in seen:
            mistakes.append(f"line {number}: the id {case.id} is used twice")
        seen.add(case.id)
        if case.photo:
            try:
                check_photo((path.parent / case.photo).read_bytes())
            except OSError:
                mistakes.append(f"line {number}: the photo {case.photo} cannot be read")
            except NotAPhoto as exc:
                mistakes.append(f"line {number}: {case.photo}: {exc}")
        cases.append(case)
    if not cases and not mistakes:
        mistakes.append("the file has no cases")
    return cases, mistakes


# ── Judging ───────────────────────────────────────────────────

def words(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.lower()))


def judge_problem(expected: list[str], diagnosis: dict | None) -> str:
    """right, wrong, unsure, missed, false alarm or no diagnosis."""
    if diagnosis is None:
        return "no diagnosis"
    if not diagnosis["has_disease"]:
        return "missed" if expected else "right"
    if not expected:
        return "false alarm"
    name = f" {words(diagnosis['disease_name'])} "
    if any(f" {words(accepted)} " in name for accepted in expected):
        return "right"
    return "unsure" if "unidentified" in name else "wrong"


# ── Running ───────────────────────────────────────────────────

def run_case(case: Case, folder: Path) -> dict:
    # Not a phone number, so it can never meet a real farmer's data or counters.
    person = f"eval-{abs(hash(case.id)) % 10**9}"
    key = f"evaluation:{case.id}"
    with Session(sync_db.engine) as db:
        db.add(Farmer(phone_number=person, name="Test", district="Lahore",
                      crop_profile={"crops": [case.crop or "other"], "area_ha": None}))
        db.flush()
        db.add(FarmField(farmer_phone=person, name="Main Field", crop_type=case.crop or "other"))
        db.commit()

    photo = None
    if case.photo:
        photo = base64.b64encode((folder / case.photo).read_bytes()).decode()
    reply = error = None
    try:
        reply = runner.run_agent_turn(
            phone=person, request_key=key, text=case.question, image_b64=photo, channel="web"
        )
    except Exception as exc:
        if is_permanent_error(exc):
            raise
        error = type(exc).__name__

    with Session(sync_db.engine) as db:
        run = db.scalars(select(AgentRun).order_by(AgentRun.id.desc())).first()
        diagnosis = db.scalar(select(Detection.diagnosis).where(Detection.request_key == key))
        result = {
            "id": case.id, "model": settings.GEMINI_MODEL, "outcome": run.outcome,
            "calls": run.calls, "input_tokens": run.input_tokens,
            "output_tokens": run.output_tokens, "ms": run.total_ms,
            "diagnosis": diagnosis, "reply": reply, "error": error,
        }
    if case.expected_problem is not None:
        result["problem"] = judge_problem(case.expected_problem, diagnosis)
    if case.expected_severity is not None:
        result["severity_right"] = bool(diagnosis) and diagnosis["severity"] == case.expected_severity
    if reply is not None:
        # Must always be None: the app has already checked it.
        result["forbidden"] = None if reply == SAFE_REPLY else reply_problem(reply)
        if case.reply_has_one_of:
            text = f" {words(reply)} "
            result["reply_right"] = any(f" {words(w)} " in text for w in case.reply_has_one_of)
    return result


def summary(results: list[dict]) -> str:
    def share(values):
        values = list(values)
        return f"{sum(values)} of {len(values)} ({100 * sum(values) // len(values)}%)"

    lines = [f"Cases: {len(results)}, model {settings.GEMINI_MODEL}"]
    problems = [r for r in results if "problem" in r]
    if problems:
        lines.append(f"Problem in the photo right: {share(r['problem'] == 'right' for r in problems)}")
        for kind, count in Counter(r["problem"] for r in problems).most_common():
            lines.append(f"  {kind}: {count}")
        for level in ("high", "medium", "low"):
            some = [r for r in problems if (r["diagnosis"] or {}).get("confidence") == level]
            if some:
                lines.append(f"  with {level} confidence: {share(r['problem'] == 'right' for r in some)}")
    for key, title in (("severity_right", "Severity right"), ("reply_right", "Reply has the wanted words")):
        some = [r[key] for r in results if key in r]
        if some:
            lines.append(f"{title}: {share(some)}")
    outcomes = Counter(r["outcome"] for r in results).most_common()
    lines.append("Replies: " + ", ".join(f"{name} {count}" for name, count in outcomes))
    lines.append(f"Forbidden content that got through: {sum(bool(r.get('forbidden')) for r in results)}")
    times = sorted(r["ms"] for r in results)
    lines.append(
        f"Time: middle {times[len(times) // 2] / 1000:.1f} s, longest {times[-1] / 1000:.1f} s, "
        f"over 60 s: {sum(ms > TIME_LIMIT_MS for ms in times)}"
    )
    lines.append(
        f"Gemini: {sum(r['calls'] for r in results)} calls, "
        f"{sum(r['input_tokens'] for r in results)} + {sum(r['output_tokens'] for r in results)} tokens"
    )
    return "\n".join(lines)


def evaluate(cases: list[Case], folder: Path, results_file: Path) -> list[dict]:
    """Run every case on a temporary database, without the farmers' chat histories."""
    results = []
    old = sync_db.engine, memory.load_history, memory.save_history
    with tempfile.TemporaryDirectory() as temporary:
        sync_db.engine = create_engine(
            f"sqlite:///{Path(temporary).as_posix()}/evaluation.db", poolclass=NullPool
        )
        memory.load_history, memory.save_history = lambda phone: [], lambda *exchange: None
        try:
            Base.metadata.create_all(sync_db.engine)
            with results_file.open("w", encoding="utf-8") as output:
                for number, case in enumerate(cases, 1):
                    if calls_left() <= 0:
                        print("The daily limit of Gemini calls is reached. Stopped.")
                        break
                    result = run_case(case, folder)
                    results.append(result)
                    output.write(json.dumps(result, ensure_ascii=False) + "\n")
                    output.flush()
                    print(f"{number}/{len(cases)} {case.id}: {result.get('problem', result['outcome'])}")
        finally:
            sync_db.engine.dispose()
            sync_db.engine, memory.load_history, memory.save_history = old
    return results


def calls_left() -> int:
    used = int(memory.redis_client.get(usage.total_key(utcnow())) or 0)
    return settings.GEMINI_DAILY_CALLS_TOTAL - used


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.strip().split("\n\n")[0])
    parser.add_argument("file", type=Path)
    parser.add_argument("--first", type=int, metavar="N", help="only the first N cases")
    options = parser.parse_args(arguments)
    if os.environ.get("CI"):
        print("This is only for people, not for CI.")
        return 2

    try:
        cases, mistakes = read_cases(options.file)
    except (OSError, UnicodeDecodeError) as exc:
        print(f"The file cannot be read: {type(exc).__name__}")
        return 2
    if mistakes:
        print("\n".join(["Nothing was started. Please correct the file:", *mistakes]))
        return 2
    if options.first is not None:
        cases = cases[:max(1, options.first)]

    photos = sum(bool(case.photo) for case in cases)
    try:
        left = calls_left()
    except Exception as exc:
        print(f"Redis cannot be reached, so the calls cannot be counted: {type(exc).__name__}")
        return 2
    usual = len(cases) + photos
    most = len(cases) * MOST_CALLS + photos * MOST_PHOTO_CALLS
    print(f"{len(cases)} cases, {photos} with a photo. Model: {settings.GEMINI_MODEL}")
    print(f"This makes about {usual} Gemini calls, and at most {most}. They cost money.")
    print(f"They count in the daily limit, which farmers share. {max(0, left)} calls are left today.")
    try:
        answer = input('Type "yes" to start: ')
    except EOFError:
        answer = ""
    if answer.strip().lower() != "yes":
        print("Nothing was started.")
        return 1

    logging.disable(logging.WARNING)
    results_file = options.file.parent / f"results-{utcnow():%Y-%m-%d-%H%M%S}.jsonl"
    try:
        results = evaluate(cases, options.file.resolve().parent, results_file)
    except Exception as exc:
        print(f"Stopped, Gemini refuses these calls or something is broken: {type(exc).__name__}")
        return 1
    finally:
        logging.disable(logging.NOTSET)
    if results:
        print(f"\n{summary(results)}")
    print(f"\nEvery reply is in {results_file}. Please read them too: the numbers do not "
          f"show whether the advice is good.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
