"""Coach quality evaluation (`careerpilot coach-eval`): the harness itself, with deterministic fake models."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from careerpilot.core.db import SessionFactory
from careerpilot.core.llm import LLMUnavailableError, Message
from careerpilot.modules.coach import evals
from tests.fakes import FakeCoachLLM

CASES = Path(__file__).resolve().parents[3] / "content" / "evals" / "open-answers.yaml"


class JudgingLLM(FakeCoachLLM):
    """Scores an answer by how many words it shares with the reference: a crude but deterministic judge."""

    async def structured(
        self, messages: list[Message], schema: dict[str, Any], *, temperature: float = 0.4
    ) -> dict[str, Any]:
        out = await super().structured(messages, schema, temperature=temperature)
        if "scores" in schema.get("properties", {}):
            prompt = messages[-1].content
            ref = re.search(r"Reference points[^:]*: (.*)", prompt)
            answer = re.search(r"<<<\n(.*?)\n>>>", prompt, re.S)
            words = lambda t: set(re.findall(r"[a-z]{4,}", (t or "").lower()))  # noqa: E731
            overlap = len(words(ref.group(1) if ref else "") & words(answer.group(1) if answer else ""))
            out["scores"] = dict.fromkeys(out["scores"], min(5, overlap))
        return out


def test_dataset_is_valid_and_every_answer_passes_the_gate() -> None:
    from careerpilot.modules.coach import evaluation as ev

    cases = evals.load_open_cases(CASES)
    assert len(cases) >= 6 and len({c["id"] for c in cases}) == len(cases)
    for c in cases:
        # Off-topic answers must reach the model: the point is to check the model, not the gate.
        for kind in ("strong", "weak", "off_topic"):
            assert ev.answer_problem(c[kind], code=False) is None, (c["id"], kind)


async def test_key_consistency_counts_agreement_and_contradictions(content: None) -> None:
    async with SessionFactory() as db:
        good = await evals.key_consistency(db, FakeCoachLLM(), limit=5)
        bad = await evals.key_consistency(db, FakeCoachLLM(contradict_key=True), limit=5)
    assert good["questions"] == 5 and good["agreed"] == 5 and good["rate"] == 1.0 and good["passed"]
    assert bad["contradicted"] == 5 and bad["rate"] == 0.0 and not bad["passed"]
    assert bad["failures"][0]["problem"] == "contradicted the answer key"


async def test_private_captures_are_never_sent(content: None) -> None:
    async with SessionFactory() as db:
        items = await evals.keyed_questions(db, limit=1000)
    assert items and all(v.answer_key for v, _ in items)
    from careerpilot.modules.content.models import Question

    async with SessionFactory() as db:
        for v, _ in items:
            q = await db.get(Question, v.question_id)
            assert q is not None and q.visibility == "public"


async def test_open_ranking_and_full_report(content: None) -> None:
    report = await evals.open_ranking(JudgingLLM(), evals.load_open_cases(CASES), limit=6)
    assert report["cases"] == 6 and report["passed_cases"] >= 5 and report["passed"]

    # A judge that gives every answer the same score cannot rank them: the check fails.
    flat = await evals.open_ranking(FakeCoachLLM(score=5), evals.load_open_cases(CASES), limit=2)
    assert flat["passed_cases"] == 0 and not flat["passed"]

    async with SessionFactory() as db:
        full = await evals.run(db, JudgingLLM(), key_limit=3, open_limit=2, cases_path=CASES, compact=True)
    assert full["compact"] and full["prompt_version"] == "coach-v1-compact"
    assert full["key_consistency"]["questions"] == 3 and "open_answers" in full


async def test_no_model_stops_the_evaluation(content: None) -> None:
    async with SessionFactory() as db:
        with pytest.raises(LLMUnavailableError):
            await evals.key_consistency(db, FakeCoachLLM(unavailable=True), limit=2)


async def test_cli_exit_code_follows_the_result(content: None, capsys: pytest.CaptureFixture[str]) -> None:
    from careerpilot import cli
    from careerpilot.core.llm import set_llm_override

    set_llm_override(FakeCoachLLM(contradict_key=True))
    try:
        code = await cli._coach_eval(key_limit=2, open_limit=0, out=None, compact=None)
    finally:
        set_llm_override(None)
    err = capsys.readouterr().err
    assert code == 1 and "Key consistency: 0/2" in err and "NOT PASSED" in err
