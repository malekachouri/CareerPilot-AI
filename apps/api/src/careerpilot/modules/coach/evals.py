"""Coach quality evaluation against the configured model (docs/06 §6, docs/10).

Two checks, run with the real local model by `careerpilot coach-eval`:

1. Key consistency. For keyed public questions, the model writes the teaching explanation and must name
   the same correct options as the answer key. The Phase 2 exit criterion is >= 98 % agreement. (In the app
   a contradicting explanation is discarded, so a low rate means poorer coaching, not wrong grades.)
2. Open-answer ranking. For each case in content/evals/open-answers.yaml, a strong, a weak and an off-topic
   answer are scored. A case passes when strong > weak >= off-topic, strong >= 60 and off-topic <= 30
   (a vague answer and an off-topic one may both fairly score 0).

The questions are the public original ones (CC BY 4.0); private captures are never sent.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from careerpilot.core.llm import LLMProvider, LLMUnavailableError
from careerpilot.modules.coach import evaluation as ev
from careerpilot.modules.coach.agents import AGENTS, Agent
from careerpilot.modules.content.models import (
    AUTO_GRADED_TYPES,
    Question,
    QuestionVersion,
    question_categories,
)
from careerpilot.modules.kb import service as kb
from careerpilot.modules.taxonomy.models import Category

KEY_TARGET = 0.98
OPEN_TARGET = 0.8  # share of open-answer cases ranked correctly
STRONG_MIN, OFF_TOPIC_MAX = 60, 30


def agent_for(categories: list[str]) -> Agent:
    """The first agent whose topics cover the question; DevOps otherwise."""
    for agent in AGENTS.values():
        if set(agent.categories) & set(categories):
            return agent
    return AGENTS["devops"]


async def keyed_questions(db: AsyncSession, limit: int) -> list[tuple[QuestionVersion, list[str]]]:
    rows = await db.execute(
        select(Question, QuestionVersion)
        .join(QuestionVersion, QuestionVersion.id == Question.current_version_id)
        .where(
            Question.visibility == "public",
            Question.status == "published",
            QuestionVersion.type.in_([t.value for t in AUTO_GRADED_TYPES]),
        )
        .order_by(Question.created_at, Question.id)
    )
    out: list[tuple[QuestionVersion, list[str]]] = []
    for q, v in rows.all():
        if not v.answer_key:
            continue
        cats = list(
            await db.scalars(
                select(Category.slug)
                .join(question_categories, question_categories.c.category_id == Category.id)
                .where(question_categories.c.question_id == q.id)
            )
        )
        out.append((v, cats))
        if len(out) >= limit:
            break
    return out


async def key_consistency(
    db: AsyncSession, llm: LLMProvider, *, limit: int, compact: bool | None = None, progress: Any = None
) -> dict[str, Any]:
    items = await keyed_questions(db, limit)
    agreed, contradicted, errors, seconds = 0, 0, 0, []
    failures: list[dict[str, Any]] = []
    for i, (v, cats) in enumerate(items, start=1):
        passages = await kb.search(db, v.stem, user_id=None, k=4, exclude_question_id=v.question_id)
        started = time.monotonic()
        try:
            data = await ev.enrich_closed(llm, agent_for(cats), v, passages, compact=compact)
        except LLMUnavailableError:
            raise  # no model: the evaluation cannot run at all
        except ValueError as exc:  # invalid or cut-off output
            errors += 1
            failures.append({"stem": v.stem[:120], "problem": f"invalid output: {exc}"})
            data = {}
        seconds.append(time.monotonic() - started)
        if data is None:
            contradicted += 1
            failures.append({"stem": v.stem[:120], "problem": "contradicted the answer key"})
        elif data:
            agreed += 1
        if progress:
            progress(f"key consistency {i}/{len(items)}")
    total = agreed + contradicted + errors
    rate = agreed / total if total else 0.0
    return {
        "questions": total,
        "agreed": agreed,
        "contradicted": contradicted,
        "invalid_output": errors,
        "rate": round(rate, 3),
        "target": KEY_TARGET,
        "passed": total > 0 and rate >= KEY_TARGET,
        "avg_seconds": round(sum(seconds) / len(seconds), 1) if seconds else None,
        "failures": failures[:20],
    }


def load_open_cases(path: Path) -> list[dict[str, Any]]:
    cases = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    for c in cases:
        missing = {"agent", "question", "strong", "weak", "off_topic"} - set(c)
        if missing:
            raise ValueError(f"open-answer case {c.get('id')!r} lacks {sorted(missing)}")
        if c["agent"] not in AGENTS:
            raise ValueError(f"open-answer case {c.get('id')!r}: unknown agent {c['agent']!r}")
    return cases


async def open_ranking(
    llm: LLMProvider,
    cases: list[dict[str, Any]],
    *,
    limit: int,
    compact: bool | None = None,
    progress: Any = None,
) -> dict[str, Any]:
    results, seconds = [], []
    for i, case in enumerate(cases[:limit], start=1):
        agent = AGENTS[case["agent"]]
        scores: dict[str, int] = {}
        for kind in ("strong", "weak", "off_topic"):
            started = time.monotonic()
            try:
                out = await ev.evaluate_open(
                    llm,
                    agent,
                    question=case["question"],
                    answer=case[kind],
                    reference=case.get("reference"),
                    passages=[],
                    compact=compact,
                )
                scores[kind] = int(out["score"])
            except LLMUnavailableError:
                raise
            except ValueError:
                scores[kind] = -1  # invalid output counts as a failed case
            seconds.append(time.monotonic() - started)
        ok = (
            min(scores.values()) >= 0
            and scores["strong"] > scores["weak"] >= scores["off_topic"]
            and scores["strong"] >= STRONG_MIN
            and scores["off_topic"] <= OFF_TOPIC_MAX
        )
        results.append({"id": case.get("id"), "agent": agent.slug, "scores": scores, "passed": ok})
        if progress:
            progress(f"open answers {i}/{min(limit, len(cases))}")
    passed = sum(1 for r in results if r["passed"])
    return {
        "cases": len(results),
        "passed_cases": passed,
        "rate": round(passed / len(results), 3) if results else 0.0,
        "target": OPEN_TARGET,
        "passed": bool(results) and passed / len(results) >= OPEN_TARGET,
        "rule": f"strong > weak >= off-topic, strong >= {STRONG_MIN}, off-topic <= {OFF_TOPIC_MAX}",
        "avg_seconds_per_answer": round(sum(seconds) / len(seconds), 1) if seconds else None,
        "results": results,
    }


async def run(
    db: AsyncSession,
    llm: LLMProvider,
    *,
    key_limit: int,
    open_limit: int,
    cases_path: Path,
    compact: bool | None = None,
    progress: Any = None,
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "model": f"{llm.name}:{llm.model}",
        "compact": ev.is_compact(compact),
        "prompt_version": ev.prompt_version(compact),
    }
    if key_limit > 0:
        report["key_consistency"] = await key_consistency(
            db, llm, limit=key_limit, compact=compact, progress=progress
        )
    if open_limit > 0:
        report["open_answers"] = await open_ranking(
            llm, load_open_cases(cases_path), limit=open_limit, compact=compact, progress=progress
        )
    parts = [report[k] for k in ("key_consistency", "open_answers") if k in report]
    report["passed"] = bool(parts) and all(p["passed"] for p in parts)
    return report
