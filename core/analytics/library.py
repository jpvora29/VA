"""The deterministic analytics primitive library (Phase 2).

Each primitive encodes a known recipe (see ``core/rules/gpr.py`` /
``core/rules/survey.py``) as a tested, parametrized query over the SQLite DB,
returning provenance-bearing `AnalyticsFact`s. Aggregation is pushed down to
SQLite; Python only shapes the result. None of the numbers are LLM-generated.

Tiers (see the plan):
  - Tier 1 atomic: `compute_breakdown`, `compute_rank`, `compute_yoy`
    (shared, flow-agnostic); `compute_share_of_portfolio`, `compute_market_presence`
    (GPR premium domain).
  - Tier 2 composite: `find_whitespace` — composes tier-1 primitives and owns ONLY
    the gap rule (no peer/market math of its own).

Primitives take an injected SQLAlchemy `engine` (defaulting lazily to the process
engine), so they unit-test against an in-memory DB. They are NOT yet wired into
the live app or the registry — that is Phase 3.

**Two executors, one contract.** When the injected "engine" is a
:class:`~core.analytics.frames.FrameSource` — an uploaded dataset, whose tables are
DataFrames and whose columns are whatever the user's spreadsheet had — the call is
routed to its pandas twin in :mod:`core.analytics.pandas_library` (`@_on_frames`).
Same arguments, same facts, no SQL. The composites need no routing of their own:
they are Python over other primitives and thread the same source down.
"""
from __future__ import annotations

from dataclasses import replace
from functools import wraps
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.analytics import pandas_library as P
from core.analytics.frames import as_frame_source, on_frames
from core.analytics.periods import (
    PERIODS_PER_YEAR,
    period_expr,
    period_in_year_expr,
    period_label,
    without_period_filters,
    year_expr,
)
from core.analytics.sql import (
    flow_spec,
    peer_country_column,
    resolve_engine,
    resolve_measure,
    run_rows,
    safe_column,
    where_clause,
)
from core.analytics.movement import compute_aligned_periods, compute_contribution
from core.analytics.types import AnalyticsFact, PrimitiveArgs


# ── Whitespace policy ───────────────────────────────────────────────────────
# The one approved participation rule, named once so the primitive, the lens
# prose and the glossary cannot drift apart (implementation plan, Phase 1.7).
#
# What SHIPS is absence: the carrier has no premium at all in a slice the market
# writes. The plan's wider definition — "absent OR materially thin" — needs a
# calibrated thinness threshold and a rule for distinguishing a genuine zero from
# unknown participation, neither of which ICG has settled. Rather than encode an
# invented threshold as though it were approved, the knobs stay explicit and the
# default stays at the rule the data can actually support.

#: Carrier premium at or below this counts as no participation. 0.0 means
#: "literally absent" and is deliberately NOT a thinness threshold.
ABSENT_PARTICIPATION = 0.0

#: Marsh-book premium above this counts as a market worth noting. 0.0 means "any
#: premium at all" — a placeholder for the uncalibrated meaningful-book size, not
#: a business judgement that every non-empty slice is material.
ANY_MARKET_PRESENCE = 0.0

#: How a returned whitespace fact may be described in prose.
ABSENT = "absent"
THIN = "thin"


def whitespace_rule(near_zero: float, material: float) -> str:
    """Which participation claim the applied thresholds actually support."""
    return ABSENT if near_zero <= ABSENT_PARTICIPATION else THIN


#: The two-executor routing decorator, now shared with `core.analytics.movement`
#: (see `core.analytics.frames.on_frames`). Kept under the old private name so the
#: dozens of decorated primitives below read exactly as they did.
_on_frames = on_frames


def _num(value: Any) -> float:
    """Coerce a possibly-null SQL aggregate to a float."""
    try:
        return float(value) if value is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def _cut_columns(spec, group_by) -> List[str]:
    return [safe_column(spec, c) for c in group_by]


def _measure_by_cut(
    spec, engine, *, column: str, agg: str, group_by, filters: Dict[str, Any]
) -> Tuple[List[str], List[Dict[str, Any]]]:
    """SELECT agg(measure) per group_by cut — the shared aggregation core."""
    cuts = _cut_columns(spec, group_by)
    params: Dict[str, Any] = {}
    where = where_clause(spec, filters, params)
    cut_sel = ", ".join(f'"{c}"' for c in cuts)
    select = (cut_sel + ", " if cut_sel else "") + f'{agg}("{column}") AS value'
    group = f" GROUP BY {cut_sel}" if cut_sel else ""
    sql = f'SELECT {select} FROM "{spec.primary_table}"{where}{group} ORDER BY value DESC'
    return cuts, run_rows(engine, sql, params)


# ── Tier 1 — atomic, shared ────────────────────────────────────────────────

@_on_frames(P.compute_breakdown)
def compute_breakdown(
    args: PrimitiveArgs, *, top_n: int = 0, engine: Optional[Any] = None
) -> List[AnalyticsFact]:
    """The measure (premium/score) per group_by cut, under the given filters.

    ``top_n`` keeps only the N largest cuts ("top 5 clients"); 0 keeps them all.
    """
    spec = flow_spec(args.flow)
    eng = resolve_engine(engine)
    column, agg = resolve_measure(spec, args.metric)
    cuts, rows = _measure_by_cut(
        spec, eng, column=column, agg=agg, group_by=args.group_by, filters=args.filters
    )
    if cuts and top_n > 0:
        rows = rows[:top_n]
    return [
        AnalyticsFact(
            name="breakdown",
            value=_num(row["value"]),
            unit=column,
            rendered=f'{_num(row["value"]):,.1f}',
            dims={c: row[c] for c in cuts},
            support=[row],
            formula=f'{agg}({column}) by {", ".join(cuts) or "all"}',
        )
        for row in rows
    ]


@_on_frames(P.compute_rank)
def compute_rank(
    args: PrimitiveArgs, *, rank_by: str = "", engine: Optional[Any] = None
) -> List[AnalyticsFact]:
    """Rank entities by the measure, within each group_by cut.

    ``rank_by`` names what is ranked: carriers by default, or any dimension column
    ("rank the products"). A cut on the ranked column itself is ignored.
    """
    spec = flow_spec(args.flow)
    if rank_by and rank_by not in spec.columns:
        return []
    eng = resolve_engine(engine)
    column, agg = resolve_measure(spec, args.metric)
    entity = rank_by or spec.entity_columns.get("carrier")
    cuts = [c for c in _cut_columns(spec, args.group_by) if c != entity]
    params: Dict[str, Any] = {}
    where = where_clause(spec, args.filters, params)
    cut_sel = ", ".join(f'"{c}"' for c in cuts)
    group_cols = ", ".join([f'"{entity}"'] + [f'"{c}"' for c in cuts])
    partition = f"PARTITION BY {cut_sel} " if cut_sel else ""
    count_over = f"PARTITION BY {cut_sel}" if cut_sel else ""
    sql = f"""
        WITH agg AS (
            SELECT "{entity}" AS entity{", " + cut_sel if cut_sel else ""},
                   {agg}("{column}") AS measure
            FROM "{spec.primary_table}"{where}
            GROUP BY {group_cols}
        )
        SELECT *, RANK() OVER ({partition}ORDER BY measure DESC) AS rank,
                  COUNT(*) OVER ({count_over}) AS of_n
        FROM agg
        ORDER BY {(cut_sel + ", ") if cut_sel else ""}rank
    """
    rows = run_rows(eng, sql, params)
    facts: List[AnalyticsFact] = []
    for row in rows:
        dims = {"entity": row["entity"], **{c: row[c] for c in cuts}}
        facts.append(
            AnalyticsFact(
                name="rank",
                value=int(row["rank"]),
                unit="rank",
                rendered=f'#{int(row["rank"])} of {int(row["of_n"])}',
                dims=dims,
                support=[row],
                formula=f"RANK() over {agg}({column}) desc",
            )
        )
    return facts


@_on_frames(P.compute_yoy)
def compute_yoy(args: PrimitiveArgs, *, engine: Optional[Any] = None) -> List[AnalyticsFact]:
    """Year-over-year % change of the measure, per group_by cut.

    YoY = (current - prior) / prior * 100. Emits a fact only for periods that
    have a prior year (the first year has no YoY).
    """
    spec = flow_spec(args.flow)
    eng = resolve_engine(engine)
    column, agg = resolve_measure(spec, args.metric)
    year = spec.date_columns.get("year")
    cuts = _cut_columns(spec, args.group_by)
    params: Dict[str, Any] = {}
    where = where_clause(spec, args.filters, params)
    cut_sel = ", ".join(f'"{c}"' for c in cuts)
    group_cols = ", ".join([f'"{year}"'] + [f'"{c}"' for c in cuts])
    partition = f"PARTITION BY {cut_sel} " if cut_sel else ""
    sql = f"""
        WITH agg AS (
            SELECT "{year}" AS yr{", " + cut_sel if cut_sel else ""},
                   {agg}("{column}") AS measure
            FROM "{spec.primary_table}"{where}
            GROUP BY {group_cols}
        )
        SELECT *, LAG(measure) OVER ({partition}ORDER BY yr) AS prev,
                  LAG(yr) OVER ({partition}ORDER BY yr) AS prior_year
        FROM agg
        ORDER BY yr
    """
    rows = run_rows(eng, sql, params)
    facts: List[AnalyticsFact] = []
    for row in rows:
        prev = row.get("prev")
        if prev in (None, 0) or _num(prev) == 0.0:
            continue
        pct = round((_num(row["measure"]) - _num(prev)) / _num(prev) * 100, 1)
        dims = {"year": row["yr"], **{c: row[c] for c in cuts}}
        facts.append(
            AnalyticsFact(
                name="yoy",
                value=pct,
                unit="%",
                rendered=f"{pct:+.1f}%",
                dims=dims,
                support=[dict(row, measure_name=column)],
                formula="(current - prior) / prior * 100, by year",
            )
        )
    return facts


# ── Tier 1 — atomic, GPR premium domain ────────────────────────────────────

@_on_frames(P.compute_share_of_portfolio)
def compute_share_of_portfolio(
    args: PrimitiveArgs, *, engine: Optional[Any] = None
) -> List[AnalyticsFact]:
    """Share of Portfolio (Appetite): each cut's premium as a % of the carrier's
    own book — the exact recipe in ``core/rules/gpr.py``."""
    spec = flow_spec(args.flow)
    eng = resolve_engine(engine)
    column, _ = resolve_measure(spec, args.metric or "premium")
    carrier = spec.entity_columns.get("carrier")
    cuts = _cut_columns(spec, args.group_by)
    params: Dict[str, Any] = {}
    where = where_clause(spec, args.filters, params)
    cut_sel = ", ".join(f'"{c}"' for c in cuts)
    group_cols = ", ".join([f'"{carrier}"'] + [f'"{c}"' for c in cuts])
    sql = f"""
        SELECT "{carrier}" AS carrier{", " + cut_sel if cut_sel else ""},
               SUM("{column}") AS carrier_premium,
               ROUND(100.0 * SUM("{column}")
                     / NULLIF(SUM(SUM("{column}")) OVER (PARTITION BY "{carrier}"), 0), 1) AS sop_pct
        FROM "{spec.primary_table}"{where}
        GROUP BY {group_cols}
        ORDER BY sop_pct DESC
    """
    rows = run_rows(eng, sql, params)
    return [
        AnalyticsFact(
            name="share_of_portfolio",
            value=_num(row["sop_pct"]),
            unit="%",
            rendered=f'{_num(row["sop_pct"]):.1f}%',
            dims={"carrier": row["carrier"], **{c: row[c] for c in cuts}},
            support=[row],
            formula="SUM(Premium) per cut / carrier total Premium * 100",
        )
        for row in rows
    ]


@_on_frames(P.compute_market_presence)
def compute_market_presence(
    args: PrimitiveArgs, *, engine: Optional[Any] = None
) -> List[AnalyticsFact]:
    """Marsh/market premium per cut: total premium under all filters EXCEPT the
    carrier filter — the context a whitespace gap is measured against."""
    spec = flow_spec(args.flow)
    eng = resolve_engine(engine)
    column, agg = resolve_measure(spec, args.metric or "premium")
    carrier = spec.entity_columns.get("carrier")
    filters = {k: v for k, v in args.filters.items() if k != carrier}
    cuts, rows = _measure_by_cut(
        spec, eng, column=column, agg=agg, group_by=args.group_by, filters=filters
    )
    return [
        AnalyticsFact(
            name="market_presence",
            value=_num(row["value"]),
            unit=column,
            rendered=f'{_num(row["value"]):,.1f}',
            dims={c: row[c] for c in cuts},
            support=[row],
            formula=f"{agg}({column}) per cut, carrier filter excluded",
        )
        for row in rows
    ]


def _peer_clauses(
    spec, args: PrimitiveArgs, params: Dict[str, Any], engine: Optional[Any] = None
) -> Optional[Tuple[str, List[str]]]:
    """Build the SQL clauses selecting the subject's peer set under the args' filters.

    Returns ``(carrier_col, [where clauses])`` or None when the flow has no peer
    config / no subject. Shared by the per-row peer average and the per-peer-total
    peer average so both resolve the SAME peer membership the same way. A pinned
    custom peer set overrides the Peers-table lookup; the subject's own carrier
    filter is always excluded (we want the peers, not the subject).

    When the flow declares a peer country column AND the Peers table really has
    one, the group is scoped to the selected country so the benchmark is
    like-for-like in that market.
    """
    peer = spec.peer_columns
    carrier_col = spec.entity_columns.get("carrier")
    subject = args.subject or args.filters.get(carrier_col)
    if not peer or not carrier_col or not subject:
        return None

    params["subject"] = subject
    pinned = [str(p).strip() for p in (args.peers or []) if str(p).strip()]
    if pinned:
        ph = []
        for j, p in enumerate(pinned):
            k = f"cp{j}"
            params[k] = p
            ph.append(f":{k}")
        # Collated rather than LOWER()-wrapped so a NOCASE index can serve it — see
        # ``core.analytics.sql.where_clause``.
        member_clause = f'"{carrier_col}" COLLATE NOCASE IN ({", ".join(ph)})'
    else:
        peer_where = [f'LOWER("{peer["key"]}") = LOWER(:subject)']
        country_col = peer_country_column(spec, engine) if engine is not None else peer.get("country")
        country_val = args.filters.get(spec.entity_columns.get("country"))
        if country_col and country_val:
            # Honour a multi-select country filter (IN) as well as a single value.
            cvals = list(country_val) if isinstance(country_val, (list, tuple, set)) else [country_val]
            cvals = [v for v in cvals if v not in (None, "", "all", "All")]
            if cvals:
                cph = []
                for j, v in enumerate(cvals):
                    k = f"pc{j}"
                    params[k] = v
                    cph.append(f"LOWER(:{k})")
                peer_where.append(f'LOWER("{country_col}") IN ({", ".join(cph)})')
        peer_sub = (
            f'SELECT DISTINCT "{peer["members"]}" FROM "{peer["table"]}" '
            f'WHERE {" AND ".join(peer_where)}'
        )
        member_clause = f'"{carrier_col}" IN ({peer_sub})'

    non_carrier = {k: v for k, v in args.filters.items() if k != carrier_col}
    extra = where_clause(spec, non_carrier, params)  # " WHERE …" or ""
    clauses = [member_clause]
    if extra:
        clauses.append(extra.replace(" WHERE ", "", 1))
    return carrier_col, clauses


@_on_frames(P.compute_peer_average)
def compute_peer_average(args: PrimitiveArgs, *, engine: Optional[Any] = None) -> List[AnalyticsFact]:
    """The peer group's per-ROW average of the measure, per group_by cut.

    AVG over the peer set's rows — the right shape for an averaged-by-row metric
    like a survey score (used by `find_service_gaps`). For an additive measure like
    premium, prefer `compute_peer_average_total` (a peer's contribution is its
    total, not its per-row average). Peer AVERAGE only, never individual peers.
    """
    spec = flow_spec(args.flow)
    eng = resolve_engine(engine)
    # Aggregation is AVG regardless of the metric's own (the rules/gpr.py /
    # rules/survey.py definition resolves the measure column, averages across rows).
    column, _ = resolve_measure(spec, args.metric)
    agg = "AVG"
    cuts = _cut_columns(spec, args.group_by)
    params: Dict[str, Any] = {}
    parts = _peer_clauses(spec, args, params, eng)
    if parts is None:
        return []
    _carrier_col, clauses = parts

    cut_sel = ", ".join(f'"{c}"' for c in cuts)
    select = (cut_sel + ", " if cut_sel else "") + f'{agg}("{column}") AS value'
    group = f" GROUP BY {cut_sel}" if cut_sel else ""
    sql = (
        f'SELECT {select} FROM "{spec.primary_table}" '
        f'WHERE {" AND ".join(clauses)}{group} ORDER BY value DESC'
    )
    rows = run_rows(eng, sql, params)
    return [
        AnalyticsFact(
            name="peer_average",
            value=round(_num(row["value"]), 2),
            unit=column,
            rendered=f'{_num(row["value"]):,.2f}',
            dims={c: row[c] for c in cuts},
            support=[row],
            formula=f"{agg}({column}) over the subject's peer set",
        )
        for row in rows
    ]


@_on_frames(P.compute_peer_average_total)
def compute_peer_average_total(args: PrimitiveArgs, *, engine: Optional[Any] = None) -> List[AnalyticsFact]:
    """Average of each peer's TOTAL measure: SUM per peer carrier, then AVG across peers.

    The correct 'aggregate peer average' for additive measures like premium — a
    peer's contribution is its total in scope, so the subject's total compares
    like-for-like. (Contrast `compute_peer_average`, which averages per row and is
    only meaningful for averaged metrics like scores.) Confidential: `dims['peers']`
    carries only the peer COUNT, never a name.

    Honours `group_by` like every other primitive: the peer total is summed WITHIN
    each cut before averaging across peers, giving one fact per cut. Without that
    the cut was silently dropped and a single portfolio-wide average came back — so
    a "peer premium by product line" answer repeated the same number against every
    product line.
    """
    spec = flow_spec(args.flow)
    eng = resolve_engine(engine)
    column, agg = resolve_measure(spec, args.metric)  # SUM for premium
    cuts = _cut_columns(spec, args.group_by)
    params: Dict[str, Any] = {}
    parts = _peer_clauses(spec, args, params, eng)
    if parts is None:
        return []
    carrier_col, clauses = parts

    # Inner: each peer's total WITHIN the cut. Outer: the average across peers of
    # those totals, per cut — so `n` is the number of peers present in that cut,
    # not in the portfolio.
    cut_sel = ", ".join(f'"{c}"' for c in cuts)
    inner_group = ", ".join([*(f'"{c}"' for c in cuts), f'"{carrier_col}"'])
    sql = (
        f'SELECT {cut_sel + ", " if cut_sel else ""}AVG(carrier_total) AS value, '
        f"COUNT(*) AS n FROM ("
        f'  SELECT {cut_sel + ", " if cut_sel else ""}{agg}("{column}") AS carrier_total '
        f'  FROM "{spec.primary_table}" '
        f'  WHERE {" AND ".join(clauses)} GROUP BY {inner_group}'
        f")"
        + (f" GROUP BY {cut_sel} ORDER BY value DESC" if cut_sel else "")
    )
    rows = run_rows(eng, sql, params)
    return [
        AnalyticsFact(
            name="peer_average_total",
            value=round(_num(row["value"]), 2),
            unit=column,
            rendered=f'{_num(row["value"]):,.2f}',
            dims={**{c: row[c] for c in cuts}, "peers": int(row.get("n") or 0)},
            support=[row],
            formula=f"AVG over peers of {agg}({column}) — average of peer totals",
        )
        for row in rows
        if row.get("value") is not None
    ]


@_on_frames(P.compute_share_of_wallet)
def compute_share_of_wallet(args: PrimitiveArgs, *, engine: Optional[Any] = None) -> List[AnalyticsFact]:
    """Share of Wallet: the carrier's premium as a % of the TOTAL market premium
    for each slice (carrier / all-carriers-in-slice) — the recipe in rules/gpr.py."""
    spec = flow_spec(args.flow)
    eng = resolve_engine(engine)
    column, _ = resolve_measure(spec, args.metric or "premium")
    carrier = spec.entity_columns.get("carrier")
    subject = args.subject or args.filters.get(carrier)
    if not subject:
        return []
    cuts = _cut_columns(spec, args.group_by)
    # Denominator spans all carriers, so the subject carrier filter is excluded.
    filters = {k: v for k, v in args.filters.items() if k != carrier}
    params: Dict[str, Any] = {}
    where = where_clause(spec, filters, params)
    params["subject"] = subject
    cut_sel = ", ".join(f'"{c}"' for c in cuts)
    group_cols = ", ".join([f'"{carrier}"'] + [f'"{c}"' for c in cuts])
    partition = f"PARTITION BY {cut_sel}" if cut_sel else ""
    sql = f"""
        WITH totals AS (
            SELECT "{carrier}" AS carrier{", " + cut_sel if cut_sel else ""},
                   SUM("{column}") AS carrier_premium,
                   SUM(SUM("{column}")) OVER ({partition}) AS total_premium
            FROM "{spec.primary_table}"{where}
            GROUP BY {group_cols}
        )
        SELECT *, ROUND(100.0 * carrier_premium / NULLIF(total_premium, 0), 1) AS sow
        FROM totals
        WHERE LOWER(carrier) = LOWER(:subject)
        ORDER BY sow DESC
    """
    rows = run_rows(eng, sql, params)
    return [
        AnalyticsFact(
            name="share_of_wallet",
            value=_num(row["sow"]),
            unit="%",
            rendered=f'{_num(row["sow"]):.1f}%',
            dims={"carrier": row["carrier"], **{c: row[c] for c in cuts}},
            support=[row],
            formula="carrier premium / total market premium per slice * 100",
        )
        for row in rows
    ]


@_on_frames(P.compute_nps)
def compute_nps(args: PrimitiveArgs, *, engine: Optional[Any] = None) -> List[AnalyticsFact]:
    """Net Promoter Score per cut: %promoters (>=9) - %detractors (<=6), as a
    business-readable -100..100 number, not a raw average."""
    spec = flow_spec(args.flow)
    eng = resolve_engine(engine)
    column, _ = resolve_measure(spec, "nps")
    cuts = _cut_columns(spec, args.group_by)
    params: Dict[str, Any] = {}
    where = where_clause(spec, args.filters, params)
    cut_sel = ", ".join(f'"{c}"' for c in cuts)
    nps_expr = (
        f'ROUND(100.0 * (SUM(CASE WHEN "{column}" >= 9 THEN 1 ELSE 0 END) '
        f'- SUM(CASE WHEN "{column}" <= 6 THEN 1 ELSE 0 END)) '
        f'/ NULLIF(COUNT("{column}"), 0), 1) AS nps'
    )
    select = (cut_sel + ", " if cut_sel else "") + nps_expr
    group = f" GROUP BY {cut_sel}" if cut_sel else ""
    sql = f'SELECT {select} FROM "{spec.primary_table}"{where}{group} ORDER BY nps DESC'
    rows = run_rows(eng, sql, params)
    return [
        AnalyticsFact(
            name="nps",
            value=_num(row["nps"]),
            unit="NPS",
            rendered=f'{_num(row["nps"]):+.1f}',
            dims={c: row[c] for c in cuts},
            support=[row],
            formula="(%promoters>=9 - %detractors<=6) * 100",
        )
        for row in rows
    ]


def compute_attribute_breakdown(args: PrimitiveArgs, *, engine: Optional[Any] = None) -> List[AnalyticsFact]:
    """Survey AVG(Score) per Section/Attribute cut — the perception-domain
    breakdown. A thin specialization of `compute_breakdown` (metric defaults to
    score), rebranded so the composite that consumes it reads clearly."""
    facts = compute_breakdown(replace(args, metric=args.metric or "score"), engine=engine)
    return [
        replace(
            fact,
            name="attribute_breakdown",
            formula=f'AVG(Score) by {", ".join(args.group_by) or "all"}',
        )
        for fact in facts
    ]


# ── Tier 2 — composite ─────────────────────────────────────────────────────

def find_whitespace(
    args: PrimitiveArgs,
    *,
    engine: Optional[Any] = None,
    top_n: int = 3,
    near_zero: float = ABSENT_PARTICIPATION,
    material: float = ANY_MARKET_PRESENCE,
) -> List[AnalyticsFact]:
    """Whitespace: cuts where the carrier is absent but the market is present.

    Composes `compute_breakdown` (carrier premium, carrier filter retained) and
    `compute_market_presence` (market premium, carrier excluded); owns ONLY the
    gap rule — no premium/market math of its own.

    The two thresholds are the whole business policy, and both ship uncalibrated
    (see `ABSENT_PARTICIPATION` / `ANY_MARKET_PRESENCE`). Each returned fact
    records the rule that actually admitted it, so prose can say "writes nothing
    in X" when the rule was absence and cannot claim "materially thin" — a
    stronger, different statement — unless a caller raised `near_zero` to make it
    true.
    """
    eng = resolve_engine(engine)
    premium_args = replace(args, metric="premium")
    carrier_premium = {
        fact.dims_key: fact.value
        for fact in compute_breakdown(premium_args, engine=eng)
    }
    market = compute_market_presence(premium_args, engine=eng)
    rule = whitespace_rule(near_zero, material)

    gaps = [
        AnalyticsFact(
            name="whitespace",
            value=fact.value,
            unit=fact.unit,
            rendered=fact.rendered,
            dims=dict(
                fact.dims,
                carrier_premium=carrier_premium.get(fact.dims_key, 0.0),
                participation=rule,
                near_zero=near_zero,
                material=material,
            ),
            support=fact.support,
            formula=(
                f"carrier premium <= {near_zero:g} AND market premium > {material:g}"
            ),
        )
        for fact in market
        if carrier_premium.get(fact.dims_key, 0.0) <= near_zero and fact.value > material
    ]
    gaps.sort(key=lambda f: f.value, reverse=True)
    return gaps[:top_n]


def find_service_gaps(
    args: PrimitiveArgs,
    *,
    engine: Optional[Any] = None,
    top_n: int = 3,
    shortfall: float = 0.5,
) -> List[AnalyticsFact]:
    """Service gaps (survey sibling of whitespace): cuts where the carrier's
    score is materially below its peer average. Composes
    `compute_attribute_breakdown` (carrier score) and `compute_peer_average`
    (peer score); owns ONLY the shortfall rule — no premium/market math.
    """
    eng = resolve_engine(engine)
    score_args = replace(args, metric="score")
    carrier = {
        fact.dims_key: fact.value
        for fact in compute_attribute_breakdown(score_args, engine=eng)
    }
    peer = {fact.dims_key: fact.value for fact in compute_peer_average(score_args, engine=eng)}

    gaps: List[AnalyticsFact] = []
    for key, carrier_score in carrier.items():
        if key not in peer:
            continue
        delta = round(peer[key] - carrier_score, 2)
        if delta >= shortfall:
            gaps.append(
                AnalyticsFact(
                    name="service_gap",
                    value=delta,
                    unit="score",
                    rendered=f"-{delta} vs peer",
                    dims=dict(key),
                    support=[],
                    formula="peer avg score - carrier score >= shortfall",
                )
            )
    gaps.sort(key=lambda f: f.value, reverse=True)
    return gaps[:top_n]


# ── Tier 1 — atomic, temporal (sub-year periods from the date column) ────────


@_on_frames(P.compute_period_series)
def compute_period_series(
    args: PrimitiveArgs, *, grain: str = "month", engine: Optional[Any] = None
) -> List[AnalyticsFact]:
    """The measure per calendar period (month or quarter), in chronological order.

    The time axis for the TTM / QoQ / MoM views — derived from the flow's date
    column (GPR ``Billing_Date``), so it is real and deterministic, not synthetic.
    """
    spec = flow_spec(args.flow)
    eng = resolve_engine(engine)
    column, agg = resolve_measure(spec, args.metric)
    pexpr = period_expr(spec, grain)
    if pexpr is None:
        return []
    params: Dict[str, Any] = {}
    where = where_clause(spec, args.filters, params)
    sql = (
        f'SELECT {pexpr} AS period, {agg}("{column}") AS value '
        f'FROM "{spec.primary_table}"{where} GROUP BY period ORDER BY period'
    )
    rows = run_rows(eng, sql, params)
    return [
        AnalyticsFact(
            name="period_series",
            value=_num(row["value"]),
            unit=column,
            rendered=f'{_num(row["value"]):,.1f}',
            dims={"period": row["period"], "grain": grain},
            support=[row],
            formula=f"{agg}({column}) by {grain}",
        )
        for row in rows
        if row.get("period")
    ]


@_on_frames(P.compute_period_change)
def compute_period_change(
    args: PrimitiveArgs, *, grain: str = "month", engine: Optional[Any] = None
) -> List[AnalyticsFact]:
    """Period-over-period % change of the measure (``grain='month'`` ⇒ MoM,
    ``grain='quarter'`` ⇒ QoQ). Mirrors ``compute_yoy`` with a calendar bucket
    instead of the year column; emits nothing for the first period (no prior).
    """
    spec = flow_spec(args.flow)
    eng = resolve_engine(engine)
    column, agg = resolve_measure(spec, args.metric)
    pexpr = period_expr(spec, grain)
    if pexpr is None:
        return []
    params: Dict[str, Any] = {}
    where = where_clause(spec, args.filters, params)
    sql = f"""
        WITH agg AS (
            SELECT {pexpr} AS period, {agg}("{column}") AS measure
            FROM "{spec.primary_table}"{where}
            GROUP BY period
        )
        SELECT *, LAG(measure) OVER (ORDER BY period) AS prev FROM agg ORDER BY period
    """
    rows = run_rows(eng, sql, params)
    facts: List[AnalyticsFact] = []
    for row in rows:
        if not row.get("period"):
            continue
        prev = row.get("prev")
        if prev in (None, 0) or _num(prev) == 0.0:
            continue
        pct = round((_num(row["measure"]) - _num(prev)) / _num(prev) * 100, 1)
        facts.append(
            AnalyticsFact(
                name="period_change",
                value=pct,
                unit="%",
                rendered=f"{pct:+.1f}%",
                dims={"period": row["period"], "grain": grain},
                support=[row],
                formula=f"(current - prior) / prior * 100, by {grain}",
            )
        )
    return facts


def compute_ttm(args: PrimitiveArgs, *, engine: Optional[Any] = None) -> List[AnalyticsFact]:
    """Trailing-twelve-month rolling totals over the monthly series.

    Each fact is the sum of the measure over the 12 months ending at its period;
    the final fact's ``support`` carries the prior-TTM window and the TTM-over-TTM
    %, so a renderer can show both the rolling line and the headline TTM delta.
    """
    series = compute_period_series(args, grain="month", engine=engine)
    if len(series) < 12:
        return []
    periods = [str(f.dims["period"]) for f in series]
    values = [f.value for f in series]
    facts: List[AnalyticsFact] = []
    rolling: List[float] = []
    for i in range(11, len(values)):
        window = sum(values[i - 11 : i + 1])
        rolling.append(window)
        facts.append(
            AnalyticsFact(
                name="ttm",
                value=window,
                unit=args.metric or "premium",
                rendered=f"{window:,.1f}",
                dims={"period": periods[i], "window": "trailing12"},
                support=[],
                formula="rolling 12-month sum",
            )
        )
    if len(rolling) >= 13 and rolling[-13]:
        ttm_pct = round((rolling[-1] - rolling[-13]) / rolling[-13] * 100, 1)
        facts[-1].support.append({"prior_ttm": rolling[-13], "ttm_pct": ttm_pct})
    return facts


# ── How far the data actually reaches, and like-for-like YoY ────────────────
#
# A warehouse loaded mid-year holds a PARTIAL latest year. Comparing that stub
# against a complete prior year is the classic false decline: eight months of 2025
# against twelve of 2024 reads as -33% when nothing has actually changed. These
# three answer "how far does the data go?" deterministically, and compare only the
# span both years share.

@_on_frames(P.get_latest_year)
def get_latest_year(
    args: PrimitiveArgs, *, engine: Optional[Any] = None
) -> List[AnalyticsFact]:
    """The most recent year the data actually reaches for this scope."""
    spec = flow_spec(args.flow)
    eng = resolve_engine(engine)
    year_sql = year_expr(spec)
    if year_sql is None:
        return []
    params: Dict[str, Any] = {}
    where = where_clause(spec, without_period_filters(spec, args.filters), params)
    rows = run_rows(
        eng, f'SELECT MAX({year_sql}) AS yr FROM "{spec.primary_table}"{where}', params
    )
    year = rows[0].get("yr") if rows else None
    if year is None:
        return []
    return [
        AnalyticsFact(
            name="latest_year",
            value=float(year),
            unit="year",
            rendered=str(int(year)),
            dims={"year": int(year)},
            support=[{"year": int(year)}],
            formula=f"MAX({spec.date_columns.get('year') or 'year(date)'})",
        )
    ]


@_on_frames(P.get_latest_quarter)
def get_latest_quarter(
    args: PrimitiveArgs, *, grain: str = "quarter", engine: Optional[Any] = None
) -> List[AnalyticsFact]:
    """The most recent quarter (or month) reached, and whether its year is complete.

    ``dims["complete"]`` is the flag that matters downstream: when it is False the
    latest year is a stub, and a whole-year comparison against it is misleading —
    use :func:`compute_yoy_to_date` instead of :func:`compute_yoy`.
    """
    spec = flow_spec(args.flow)
    eng = resolve_engine(engine)
    year_sql, pin_sql = year_expr(spec), period_in_year_expr(spec, grain)
    if year_sql is None or pin_sql is None:
        return []
    params: Dict[str, Any] = {}
    where = where_clause(spec, without_period_filters(spec, args.filters), params)
    sql = f"""
        WITH base AS (
            SELECT {year_sql} AS yr, {pin_sql} AS pin
            FROM "{spec.primary_table}"{where}
        )
        SELECT (SELECT MAX(yr) FROM base) AS yr,
               MAX(CASE WHEN yr = (SELECT MAX(yr) FROM base) THEN pin END) AS pin_max,
               COUNT(DISTINCT CASE WHEN yr = (SELECT MAX(yr) FROM base)
                                   THEN pin END) AS pin_count
        FROM base
    """
    rows = run_rows(eng, sql, params)
    if not rows or rows[0].get("yr") is None or rows[0].get("pin_max") is None:
        return []
    row = rows[0]
    year, position = int(row["yr"]), int(row["pin_max"])
    label = period_label(grain, position)
    complete = position >= PERIODS_PER_YEAR[grain]
    return [
        AnalyticsFact(
            name=f"latest_{grain}",
            value=float(position),
            unit=grain,
            rendered=f"{label} {year}",
            dims={
                "year": year,
                grain: position,
                "period": f"{year}-{label}",
                "complete": complete,
                "periods_present": int(row.get("pin_count") or 0),
            },
            support=[dict(row)],
            formula=f"MAX({grain} of the latest year)",
        )
    ]


@_on_frames(P.compute_yoy_to_date)
def compute_yoy_to_date(
    args: PrimitiveArgs, *, grain: str = "quarter", engine: Optional[Any] = None
) -> List[AnalyticsFact]:
    """Like-for-like YoY: every year truncated to the span the newest year reaches.

    If the data stops at Q2 2025, this compares Q1-Q2 2025 against Q1-Q2 2024 — not
    against the whole of 2024. On a complete year the cutoff is Q4, so it returns
    exactly what :func:`compute_yoy` does; it is safe to prefer unconditionally.

    Period filters are dropped from the scope for the same reason they are in
    :func:`get_latest_year` — a comparison needs both years, so a turn pinned to one
    of them would have nothing to compare against.
    """
    spec = flow_spec(args.flow)
    eng = resolve_engine(engine)
    column, agg = resolve_measure(spec, args.metric)
    year_sql, pin_sql = year_expr(spec), period_in_year_expr(spec, grain)
    if year_sql is None or pin_sql is None:
        return []
    cuts = _cut_columns(spec, args.group_by)
    params: Dict[str, Any] = {}
    where = where_clause(spec, without_period_filters(spec, args.filters), params)
    cut_sel = ", ".join(f'"{c}"' for c in cuts)
    cut_tail = ", " + cut_sel if cut_sel else ""
    partition = f"PARTITION BY {cut_sel} " if cut_sel else ""
    sql = f"""
        WITH base AS (
            SELECT {year_sql} AS yr, {pin_sql} AS pin{cut_tail},
                   "{column}" AS m
            FROM "{spec.primary_table}"{where}
        ),
        bounds AS (
            SELECT MAX(pin) AS pin_max FROM base
            WHERE yr = (SELECT MAX(yr) FROM base)
        ),
        agg AS (
            SELECT yr{cut_tail}, {agg}(m) AS measure
            FROM base, bounds
            WHERE base.pin IS NOT NULL AND base.pin <= bounds.pin_max
            GROUP BY yr{cut_tail}
        )
        SELECT *, (SELECT pin_max FROM bounds) AS pin_max,
               LAG(measure) OVER ({partition}ORDER BY yr) AS prev,
               LAG(yr) OVER ({partition}ORDER BY yr) AS prior_year
        FROM agg
        ORDER BY yr
    """
    rows = run_rows(eng, sql, params)
    facts: List[AnalyticsFact] = []
    for row in rows:
        prev = row.get("prev")
        if prev in (None, 0) or _num(prev) == 0.0:
            continue
        pct = round((_num(row["measure"]) - _num(prev)) / _num(prev) * 100, 1)
        through = period_label(grain, row.get("pin_max"))
        facts.append(
            AnalyticsFact(
                name="yoy_to_date",
                value=pct,
                unit="%",
                rendered=f"{pct:+.1f}%",
                dims={
                    "year": row["yr"],
                    "through": through,
                    "grain": grain,
                    **{c: row[c] for c in cuts},
                },
                support=[dict(row, measure_name=column)],
                formula=(
                    f"(current - prior) / prior * 100, by year, "
                    f"both truncated to {through or grain}"
                ),
            )
        )
    return facts


# ── Dispatch ───────────────────────────────────────────────────────────────
# Name → primitive, all callable as ``fn(args, engine=engine)`` (composites carry
# defaulted tuning kwargs). The orchestrator dispatches over this map; the planner
# allowlist is its keys.
LIBRARY: Dict[str, Any] = {
    "compute_breakdown": compute_breakdown,
    "compute_rank": compute_rank,
    "compute_yoy": compute_yoy,
    "compute_yoy_to_date": compute_yoy_to_date,
    "compute_aligned_periods": compute_aligned_periods,
    "compute_contribution": compute_contribution,
    "get_latest_year": get_latest_year,
    "get_latest_quarter": get_latest_quarter,
    "compute_period_series": compute_period_series,
    "compute_period_change": compute_period_change,
    "compute_ttm": compute_ttm,
    "compute_share_of_portfolio": compute_share_of_portfolio,
    "compute_market_presence": compute_market_presence,
    "compute_peer_average": compute_peer_average,
    "compute_peer_average_total": compute_peer_average_total,
    "compute_share_of_wallet": compute_share_of_wallet,
    "compute_nps": compute_nps,
    "compute_attribute_breakdown": compute_attribute_breakdown,
    "find_whitespace": find_whitespace,
    "find_service_gaps": find_service_gaps,
}
