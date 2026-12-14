"""The data contracts that move through the Chat mode pipeline.

Every layer takes one of these and returns one of these, so the pipeline can be
read (and tested) one step at a time. All are frozen: a step that needs a changed
value builds a new one with ``dataclasses.replace``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal, Protocol

QuestionKind = Literal[
    "data_question",
    "greeting",
    "help",
    "set_preference",
    "clear_preferences",
    "off_topic",
]
AnswerShape = Literal["kpi", "table", "text"]
AnswerStatus = Literal["answered", "clarify", "reply", "unsupported"]

#: Where a filter value came from — shown beside it in the answer.
ValueSource = Literal["asked", "inherited", "preference", "default"]

#: The kinds of name a user can mention. Each maps to one column per flow.
EntityKind = Literal[
    "carrier",
    "country",
    "region",
    "product",
    "segment",
    "industry",
    "practice",
    "section",
    "attribute",
    "client",
]


# ── Layer 1 + 3: understanding ──────────────────────────────────────────────


@dataclass(frozen=True)
class EntityMention:
    """A name exactly as the user typed it, before it is matched to the data."""

    kind: str
    text: str


@dataclass(frozen=True)
class Understanding:
    """What the question asks, read once by the model."""

    question: str
    kind: QuestionKind = "data_question"
    flow: str = "gpr"
    metric: str = "premium"
    entities: tuple[EntityMention, ...] = ()
    time_phrase: str = ""
    wants_list: bool = False
    is_follow_up: bool = False
    mentions_peers: bool = False
    mentions_own_carrier: bool = False
    sub_questions: tuple[str, ...] = ()
    #: Asks for premium and survey figures together (``both_datasets``).
    compares_survey: bool = False
    #: The period tables asked for ("qoq", "mom", "ttm", "ytd"); set by ``builder``.
    period_views: tuple[str, ...] = ()
    clarify_question: str = ""
    clarify_options: tuple[str, ...] = ()
    preference_slot: str = ""
    preference_value: str = ""


# ── Layer 2: scope ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ScopeFilter:
    """One filter the answer applies, with the database values it resolved to."""

    kind: str
    column: str
    values: tuple[str, ...]
    source: ValueSource = "asked"
    asked_as: str = ""


@dataclass(frozen=True)
class OpenMention:
    """A name that could not be pinned to one value: ambiguous or unmatched."""

    kind: str
    column: str
    text: str
    options: tuple[str, ...] = ()


@dataclass(frozen=True)
class DataCoverage:
    """How far the data reaches: the latest year and the latest period in it."""

    latest_year: int
    grain: str = ""
    latest_position: int = 0

    @property
    def partial(self) -> bool:
        full = {"quarter": 4, "month": 12}.get(self.grain, 0)
        return bool(full) and 0 < self.latest_position < full


@dataclass(frozen=True)
class ResolvedPeriod:
    """The exact timeframe an answer covers, in data terms and in plain words."""

    years: tuple[int, ...]
    grain: str = ""
    first: int = 0
    last: int = 0
    #: "The last 8 quarters" starts mid-year: the first month shown, as "2023-04".
    since: str = ""
    label: str = ""
    source: ValueSource = "asked"
    note: str = ""


@dataclass(frozen=True)
class ResolvedScope:
    """Everything the answer is filtered by, after names and dates are resolved."""

    flow: str
    filters: tuple[ScopeFilter, ...] = ()
    period: ResolvedPeriod | None = None
    ambiguous: tuple[OpenMention, ...] = ()
    unmatched: tuple[OpenMention, ...] = ()
    #: The clarifying questions already answered this turn, by id.
    settled: tuple[str, ...] = ()
    #: Names the user chose to skip, so the answer can say they were not applied.
    skipped: tuple[str, ...] = ()

    def values_by_column(self) -> dict[str, list[str]]:
        return {f.column: list(f.values) for f in self.filters}

    def has_kind(self, kind: str) -> bool:
        return any(f.kind == kind for f in self.filters)

    def subject(self) -> str | None:
        """The single carrier the question is about, when there is exactly one."""
        carriers = [f for f in self.filters if f.kind == "carrier"]
        if len(carriers) == 1 and len(carriers[0].values) == 1:
            return carriers[0].values[0]
        return None


# ── HITL ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Clarification:
    """One question back to the user, with the options they can pick from."""

    qid: str
    question: str
    options: tuple[str, ...] = ()
    kind: str = ""
    column: str = ""
    term: str = ""
    allow_free_text: bool = True
    #: One line on why it matters, and one per option.
    why: str = ""
    hints: Mapping[str, str] = field(default_factory=dict)
    #: option -> what picking it does, as "action:value" (``clarify_answer.EFFECTS``).
    effects: Mapping[str, str] = field(default_factory=dict)


# ── Layers 4 + 5: plan and results ──────────────────────────────────────────


@dataclass(frozen=True)
class PlanStep:
    """One analytics tool call."""

    name: str
    metric: str = ""
    group_by: tuple[str, ...] = ()
    filters: Mapping[str, Any] = field(default_factory=dict)
    options: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ChatPlan:
    """The tool calls for one round, and whether a second round should follow."""

    steps: tuple[PlanStep, ...] = ()
    needs_second_round: bool = False
    dropped: tuple[str, ...] = ()
    #: Parts of the question the planner says no calculation covers.
    unanswered: tuple[str, ...] = ()


@dataclass(frozen=True)
class StepResult:
    """What one tool call returned: facts, display rows, and the public digest."""

    step: PlanStep
    facts: tuple[Any, ...] = ()
    rows: tuple[dict[str, Any], ...] = ()
    digest: tuple[dict[str, Any], ...] = ()
    rejected: str = ""


# ── The answer ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class KpiFigure:
    label: str
    value: str
    delta: str = ""
    delta_sign: int = 0


@dataclass(frozen=True)
class AnswerTable:
    """One titled table, for an answer that needs more than one."""

    title: str
    columns: tuple[str, ...] = ()
    rows: tuple[dict[str, str], ...] = ()


@dataclass(frozen=True)
class AnswerBody:
    """The deterministic part of an answer: a KPI, a table, or nothing."""

    shape: AnswerShape = "text"
    kpi: KpiFigure | None = None
    #: Further figures shown beside the main KPI ("How is AIG doing?": rank).
    more: tuple[KpiFigure, ...] = ()
    columns: tuple[str, ...] = ()
    rows: tuple[dict[str, str], ...] = ()
    #: The table is a top-N list, so the UI numbers its rows.
    ranked: bool = False
    #: Several titled tables ("QoQ and MoM"), shown instead of ``columns``/``rows``.
    tables: tuple[AnswerTable, ...] = ()


@dataclass(frozen=True)
class DirectAnswer:
    """An answer from fixed calculations, with no planner or writer model involved."""

    text: str
    body: AnswerBody
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class FilterLine:
    label: str
    value: str
    source: ValueSource = "asked"


@dataclass(frozen=True)
class Transparency:
    """The filters and timeframe shown under every answer."""

    filters: tuple[FilterLine, ...] = ()
    measure: str = ""
    timeframe: str = ""
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class ChatResult:
    """What the pipeline hands the UI: nothing here needs re-deriving."""

    status: AnswerStatus
    text: str = ""
    body: AnswerBody = field(default_factory=AnswerBody)
    transparency: Transparency | None = None
    clarification: Clarification | None = None
    understanding: Understanding | None = None
    scope: ResolvedScope | None = None
    asked: AskedShape | None = None


# ── Memory ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class AskedShape:
    """What a turn asked for beyond its scope, so a follow-up can ask for it again."""

    #: The question a run of follow-ups started from.
    topic: str = ""
    metric: str = ""
    wants_list: bool = False
    mentions_peers: bool = False
    steps: tuple[PlanStep, ...] = ()
    two_rounds: bool = False
    compares_survey: bool = False


@dataclass(frozen=True)
class RecentTurn:
    question: str
    answer: str = ""
    scope: ResolvedScope | None = None
    asked: AskedShape | None = None


@dataclass(frozen=True)
class ChatMemory:
    recent: tuple[RecentTurn, ...] = ()
    prefs: Mapping[str, str] = field(default_factory=dict)

    @property
    def last_scope(self) -> ResolvedScope | None:
        for turn in reversed(self.recent):
            if turn.scope is not None:
                return turn.scope
        return None

    @property
    def last_asked(self) -> AskedShape | None:
        """The shape that goes with ``last_scope``."""
        for turn in reversed(self.recent):
            if turn.scope is not None:
                return turn.asked or AskedShape(topic=turn.question)
        return None


# ── Dependencies ────────────────────────────────────────────────────────────

#: (flow, column, term) -> the stored values that match, best first.
ValueMatcher = Callable[[str, str, str], list[str]]


class PreferenceStore(Protocol):
    def load(self, user_id: Any) -> dict[str, str]: ...

    def save(self, user_id: Any, slot: str, value: str) -> None: ...

    def clear(self, user_id: Any) -> None: ...


@dataclass(frozen=True)
class ChatRequest:
    question: str
    user_id: Any = None
    thread_id: str = ""
    chat_state: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ChatDeps:
    """Everything the pipeline reaches outside itself, injected so tests can fake it.

    ``*_client`` are LangChain chat models; ``None`` means the shared tier client.
    ``on_step`` is told each layer's name as it starts, for the live status line.
    """

    today: Callable[[], date]
    matcher: ValueMatcher
    values: Callable[[str, str], list[str]]
    coverage: Callable[[str], DataCoverage | None]
    prefs: PreferenceStore
    engine: Any = None
    understand_client: Any = None
    planner_client: Any = None
    writer_client: Any = None
    on_step: Callable[[str], None] = lambda _step: None
