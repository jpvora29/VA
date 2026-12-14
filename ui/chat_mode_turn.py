"""Running one Chat mode turn as a background job, and folding it into the transcript.

The Analyst path streams a LangGraph run. Chat mode is one plain function call
(``core.chat_mode.pipeline``), so its worker is short: meter it, run it, and leave
the result on ``job.state`` for the shared finalizer to commit.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict
from typing import Any

from core.chat_mode.contracts import ChatDeps, ChatRequest, ChatResult, Clarification
from core.chat_mode.memory import next_chat_state, pending_of
from core.chat_mode.pipeline import answer_chat_question, resume_after_clarification
from core.observability import turn_context
from core.run_trace import RunRecorder, UsageCallbackHandler
from ui.chat_turn import TurnRequest
from ui.components.turn import now_stamp
from ui.jobs import Job
from ui.progress import advance as advance_progress
from ui.progress import step_for

ROUTE = "chat_mode"


def run_chat_mode_turn(
    request: TurnRequest,
    job: Job,
    *,
    deps_factory: Callable[..., ChatDeps],
    resume_answer: str | None = None,
) -> None:
    """The job worker: run the pipeline, meter it, and leave the result on the job."""
    recorder = RunRecorder()
    job.recorder = recorder
    deps = deps_factory(
        callbacks=[UsageCallbackHandler(recorder)], on_step=step_reporter(job, recorder)
    )
    chat_state = dict(request.transcript.get("chat_mode") or {})
    question = turn_question(request.transcript, chat_state, resume_answer)
    try:
        with turn_context(thread_id=request.thread_id, route=ROUTE):
            result = run_pipeline(question, request, chat_state, deps, resume_answer)
    except Exception:
        job.trace = recorder.finish("error")
        raise
    job.cancelled = job.cancel.is_set()
    job.trace = recorder.finish(
        "cancelled"
        if job.cancelled
        else ("clarify" if result.status == "clarify" else "ok")
    )
    job.state = {
        "current_route": ROUTE,
        "chat_mode_result": result_payload(result, question),
        "chat_mode_state": next_chat_state(chat_state, question, result),
        "_run": job.trace,
    }


def step_reporter(job: Job, recorder: RunRecorder) -> Callable[[str], None]:
    """Moves the live status line and the run meter as each layer starts."""

    def report(name: str) -> None:
        job.progress = advance_progress(job.progress, name)
        step = step_for(name)
        if step is not None:
            recorder.enter(name, step.label)

    return report


def run_pipeline(
    question: str,
    request: TurnRequest,
    chat_state: Mapping[str, Any],
    deps: ChatDeps,
    resume_answer: str | None,
) -> ChatResult:
    chat_request = ChatRequest(
        question=question,
        user_id=request.user_id,
        thread_id=request.thread_id,
        chat_state=chat_state,
    )
    pending = pending_of(chat_state) if resume_answer is not None else None
    if pending is None:
        return answer_chat_question(chat_request, deps)
    _question, clarification, understanding, scope = pending
    return resume_after_clarification(
        chat_request, deps, understanding, scope, clarification, resume_answer
    )


def turn_question(
    transcript: Mapping[str, Any],
    chat_state: Mapping[str, Any],
    resume_answer: str | None,
) -> str:
    """The question this turn answers: the pending one on a resume, else the newest ask."""
    pending = chat_state.get("pending") or {}
    if resume_answer is not None and pending.get("question"):
        return str(pending["question"])
    humans = [
        m for m in transcript.get("messages", []) if m.get("type") == "HumanMessage"
    ]
    return str(humans[-1].get("content") or "") if humans else ""


# ── Folding the result into the transcript ──────────────────────────────────


def result_payload(result: ChatResult, question: str) -> dict[str, Any]:
    return {
        "status": result.status,
        "question": question,
        "text": result.text,
        "body": asdict(result.body),
        "transparency": asdict(result.transparency) if result.transparency else None,
        "clarification": asdict(result.clarification) if result.clarification else None,
    }


def commit_chat_mode_turn(
    chat: dict[str, Any], state: Mapping[str, Any]
) -> dict[str, Any]:
    """The transcript with this turn's answer, or its clarifying question, added."""
    payload = state.get("chat_mode_result") or {}
    chat["mode"] = "chat"
    chat["chat_mode"] = state.get("chat_mode_state") or chat.get("chat_mode") or {}
    if payload.get("status") == "clarify" and payload.get("clarification"):
        chat["awaiting_clarification"] = True
        chat.setdefault("messages", []).append(
            clarify_message(payload["clarification"])
        )
        return chat
    chat.setdefault("messages", []).append(answer_message(payload))
    return chat


def answer_message(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "type": "AIMessage",
        "mode": "chat",
        "content": payload.get("text") or "",
        "chat_status": payload.get("status") or "answered",
        "chat_body": payload.get("body") or {},
        "transparency": payload.get("transparency"),
        "question": payload.get("question") or "",
        "route": ROUTE,
        "ts": now_stamp(),
    }


#: The chip above the question, by what is unclear; every other kind is a name.
_CLARIFY_HEADERS = {
    "meaning": "Which measure?",
    "timeframe": "Which dates?",
    "conflict": "These don't fit together",
}


def clarify_message(clarification: Mapping[str, Any]) -> dict[str, Any]:
    """The shared clarify card's payload shape, so the existing card renders it."""
    question = Clarification(
        **{**clarification, "options": tuple(clarification.get("options") or ())}
    )
    return {
        "type": "ClarifyCard",
        "payload": {
            "kind": "clarify",
            "chat_mode": True,
            "questions": [
                {
                    "id": question.qid,
                    "header": _CLARIFY_HEADERS.get(question.kind, "Which name?"),
                    "question": question.question,
                    "why": question.why,
                    "options": [
                        {"label": option, "description": question.hints.get(option, "")}
                        for option in question.options
                    ],
                    "allow_free_text": question.allow_free_text,
                }
            ],
            "answers": {},
        },
    }


def resume_answer_of(pending_answer: Any) -> str:
    """The clarify card resumes with ``{qid: answer}``; Chat mode asks one question."""
    if isinstance(pending_answer, Mapping):
        return str(next(iter(pending_answer.values()), "") or "")
    return str(pending_answer or "")
