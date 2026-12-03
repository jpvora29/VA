"""Setup callbacks: turn the form into a selection, then build a deck from it.

Generating is TWO callbacks, because a build takes minutes and a Dash callback must
return in milliseconds:

    ``start_generate``  reads every Setup control, refuses what it must, and hands the
                        selection to a background build (``studio.authoring.jobs``);
    ``poll_generate``   follows that build and, when it lands, writes the document, the
                        template preview and the jump to the canvas.

Held in ONE callback, as it used to be, a long build simply lost its answer — the browser
gave up on the request, no store was ever written, and Canvas still held the deck before
this one. ``scope_preview`` shows cheap headline figures as the filters change.
"""
from __future__ import annotations

from functools import lru_cache
from typing import Optional, Sequence

from dash import ALL, MATCH, Input, Output, State, no_update
from dash.exceptions import PreventUpdate

from logger import get_logger
from studio import carrier_entities as E
from studio.compute import FILTER_COLUMN
from studio.data import cascade_options, peer_members
from studio.page import authoring as A
from studio.page.authoring import deliverable as DV
from studio.page.authoring import period_picker as PP
from studio.page.authoring.period_picker import date_keys
from studio.template_fill import registry, slide_previews
from studio.template_fill.deck_slides import DeckSlides

from studio.authoring import jobs, supersede
from studio.authoring.period_picker import register_period_picker
from studio.authoring.setup_summary import register_setup_summary
from studio.authoring.config import BLANK, BREAKDOWNS, engine
from studio.content.report_plan import DEFAULT_AUDIENCE
from ui.shell.busy import busy_running, register_busy

log = get_logger(__name__)


def _fallback_template_path(slides):
    """A concrete template ``.pptx`` for the tdoc fallback, from the pages still ticked.

    The assembled preview drives the canvas; this path only feeds the single-template
    fallback (``new_template_doc``), so it wants the FIRST sub-deck the selection builds —
    the overall block in an ordinary deck, and whatever is left when that block has been
    unticked entirely.
    """
    from studio.template_fill.binding_map import available, template_path

    axes = [a for a in slides.axes(sorted(available())) if a != "end"]
    axis = next((a for a in ("overall", "product", "country") if a in axes),
                axes[0] if axes else None)
    try:
        return template_path(axis) if axis else registry.active_template_path()
    except Exception:  # noqa: BLE001 — fall back to whatever the registry considers active
        return registry.active_template_path()


def generation_block_reason(dataset_store, record) -> str:
    """Why Generate must not run for this data source, or "" when it may.

    A deck is premium-derived end to end (totals, YoY, rank, share of wallet),
    so custom data without a money measure can't produce one. This also stops
    the silent fallback where "My uploaded data" is selected but nothing has
    been submitted — that used to build a governed-DB deck instead.
    """
    from studio.dataset.model import premium_mapped
    from studio.dataset.repository import get_repository

    if (dataset_store or {}).get("source") != "custom":
        return ""
    if record is not None:
        return "" if premium_mapped(record) else (
            "This dataset has no Premium column and no primary measure. "
            "Map one on the Data page, then submit it."
        )
    active = (dataset_store or {}).get("active")
    saved = get_repository().get(active or "")
    if saved is None:
        return "Upload a dataset on the Data page, or switch back to the existing database."
    if not premium_mapped(saved):
        return (
            f"“{saved.name}” has no Premium column and no primary measure. "
            "Map one on the Data page, then submit it."
        )
    return f"“{saved.name}” isn't in use yet — open the Data page and choose “Use this data for the deck”."


# Filters that must NOT narrow the peer candidate list: the carrier is the subject
# (never its own peer) and the year would drop a peer just for having a quiet year.
_PEER_SCOPE_SKIP = ("carrier", "year")


def carriers_in_scope(filters, record) -> list:
    """`[{label, value}]` for every carrier that writes under the current filters.

    This is what makes the peer choices *correct*: country, region, product line and
    the rest all narrow the list, and the selected carrier is removed from it.
    """
    where = {
        FILTER_COLUMN[c]: v
        for c, v in (filters or {}).items()
        if c not in _PEER_SCOPE_SKIP and c in FILTER_COLUMN
    }
    opts = _cascade(record, ("Carrier_Group",), where).get("Carrier_Group", [])
    subject = str((filters or {}).get("carrier") or "").lower()
    return [o for o in opts if str(o.get("value", "")).lower() != subject]


# ── the three things a filter change re-derives ──────────────────────────────

# The GPR columns the Setup form filters on, in form order.
_FILTER_COLUMNS = tuple(FILTER_COLUMN.values())


def _cascade(record, columns, selected) -> dict:
    """``{column: options}`` from whichever source is in use (dataset wins over the DB)."""
    from studio.dataset.source import dataset_cascade_options

    if record is not None:
        return dataset_cascade_options(record.dataset_id, columns, selected)
    return cascade_options("gpr", columns, selected)


def option_digest(options) -> str:
    """A short, stable digest of one dropdown's option list."""
    import hashlib

    payload = repr([(o.get("label"), o.get("value")) for o in (options or [])])
    return hashlib.blake2s(payload.encode("utf-8"), digest_size=8).hexdigest()


def changed_options(options: dict, signature, token: str) -> tuple:
    """``(per-column value-or-no_update, new signature)`` — only what the browser lacks.

    A cascade recomputes all ten lists, but a filter change usually moves two or three of
    them; the rest are byte-identical to what the dropdowns already show. Re-sending those
    costs payload on the way down and a re-render on arrival, and both grow with the
    vocabulary — on a warehouse with thousands of carriers the unchanged carrier list was the
    bulk of every response. Comparing digests keeps the callback's answer to what changed.

    ``token`` identifies the rendering of the form these dropdowns belong to
    (:func:`studio.page.authoring.setup.form_token`). A re-render rebuilds them from the
    UNFILTERED lists, so a signature from a previous rendering describes something that is no
    longer on screen and every list is sent afresh.
    """
    signature = signature or {}
    previous = signature.get("digests", {}) if signature.get("token") == token else {}
    digests = {col: option_digest(opts) for col, opts in options.items()}
    fresh = {col: (options[col] if digests[col] != previous.get(col) else no_update)
             for col in options}
    return fresh, {"token": token, "digests": digests}


def cascade_filter_options(selected: dict, record) -> dict:
    """``{form filter id: options}`` — every dropdown narrowed to what the others allow.

    Pick a region and only its countries/carriers remain; pick a carrier and only the
    products, cover lines, industries and segments it writes in remain; and so on. One
    cached pass over the filter cube answers all ten columns
    (:func:`studio.data.cascade_options`).

    The QUARTER is the exception: it is not in the cube, and a quarter has no business
    narrowing the carrier list — so it is left out of the pass. It is narrowed the other
    way round, though: it offers only the quarters holding data for the selected region,
    country, carrier and year (:mod:`studio.quarter_scope`).
    """
    where = {FILTER_COLUMN[c]: v for c, v in (selected or {}).items() if c in FILTER_COLUMN}
    by_column = _cascade(record, _FILTER_COLUMNS, where)
    options = {fid: by_column[col] for fid, col in FILTER_COLUMN.items() if col in by_column}
    from studio.authoring.generate import quarter_choices

    return {**options, "quarter": quarter_choices(record, selected)}


def carrier_name_options(selected: dict, record) -> list:
    """`[{label, value}]` — the entities the chosen carrier group writes through, in scope.

    Narrowed by the same filters as every other list (the quarter aside, as there), so a
    run over Singapore offers the entities that write in Singapore. Not part of the filter
    cube: one carrier's names are a single indexed lookup, and adding the column to the cube
    would multiply its combinations for every other list.
    """
    if not (selected or {}).get("carrier"):
        return []
    where = {FILTER_COLUMN[c]: v for c, v in selected.items() if c in FILTER_COLUMN}
    return _cascade(record, (E.CARRIER_NAME_COLUMN,), where).get(E.CARRIER_NAME_COLUMN, [])


def carrier_name_memory(carrier, offered, chosen, memory) -> dict:
    """The exclusions as the picker shows them now — what a Generate should carry.

    Read off the picker itself rather than only the stored memory, so a click on Generate
    straight after unticking a name cannot race the callback that stores it.
    """
    names = [o.get("value") for o in (offered or [])]
    if not names:
        return dict(memory or {})
    return E.edited_memory(carrier, names, chosen, memory)


# ── the peer group, market by market ─────────────────────────────────────────
#
# The Peers table keys a peer group on (carrier, COUNTRY): Zurich is benchmarked against a
# different set in Singapore than in Japan, which is the whole point of a country-scoped
# group. A run over several markets therefore has several groups, and showing their union as
# one row of chips claimed a benchmark set that exists in no market at all. Each is shown
# under its own country instead — the same read-out the deck's per-country pages will use.


def peer_groups(flow: str, carrier: str, selected: dict, record) -> list:
    """``[(country, [peer…])]`` — the peer group for each selected market, in form order.

    Every group is narrowed to the carriers that actually write IN THAT COUNTRY under the
    REST of the selection (region, product line, segment…), so a peer listed for a market it
    has since left is not offered as a benchmark there. One cascade per country, answered
    from the cached filter cube.
    """
    out = []
    for country in _as_tuple((selected or {}).get("country")):
        writing = {str(o.get("value", "")).lower()
                   for o in carriers_in_scope({**(selected or {}), "country": country}, record)}
        members = peer_members(flow, carrier, country=str(country))
        out.append((str(country), [m for m in members if str(m).lower() in writing]))
    return out


def custom_peer_groups(selected: dict, record, chosen: dict | None = None) -> list:
    """``[(country, options, kept)]`` — one custom-peer picker per selected market.

    Each market offers only the carriers that write THERE under the rest of the selection,
    so a carrier absent from Japan is never offered as a Japanese peer. A selection already
    made for a market survives a filter change as long as those names still qualify.

    With no country pinned there is one picker keyed ``""`` — the run has one market
    (all of them), so it has one peer set.
    """
    chosen = chosen or {}
    countries = _as_tuple((selected or {}).get("country"))
    if not countries:
        return [("", carriers_in_scope(selected, record), _kept(chosen.get(""), ()))]
    out = []
    for country in countries:
        opts = carriers_in_scope({**(selected or {}), "country": country}, record)
        offered = {str(o.get("value", "")) for o in opts}
        out.append((country, opts, _kept(chosen.get(country), offered)))
    return out


def _kept(chosen, offered) -> list:
    """The peers still worth keeping: the ones this market still offers (``()`` = all)."""
    names = [str(p) for p in (chosen or []) if p]
    return [p for p in names if p in offered] if offered else names


def seeded_peers(selected: dict, picker_ids, current, record) -> list:
    """Each custom picker's value, seeded from the Peers table — its market's own group.

    What the author had already picked in a market is kept and the group is added to it,
    so the shortcut never throws a choice away. A custom dataset has no governed group, so
    nothing changes there.
    """
    carrier = (selected or {}).get("carrier")
    if not carrier or record is not None:
        return [no_update] * len(picker_ids or [])
    groups = dict(peer_groups("gpr", carrier, selected, record))
    out = []
    for ident, value in zip(picker_ids or [], current or [[]] * len(picker_ids or [])):
        country = str((ident or {}).get("country") or "")
        if country:
            group = groups.get(country, [])
        else:
            writing = {str(o.get("value", "")).lower() for o in carriers_in_scope(selected, record)}
            group = [m for m in peer_members("gpr", carrier) if str(m).lower() in writing]
        merged = list(dict.fromkeys([*(value or []), *map(str, group)]))
        out.append(merged)
    return out


def peer_panel_state(selected: dict, mode, record, options: dict, chosen: dict | None = None,
                     modes: dict | None = None):
    """``(custom-peer picker, wrapper style, existing-peer read-out)`` for the peer panel.

    Existing mode shows ONLY the carrier's peer group from the Peers table, as names —
    there is nothing to choose, so the custom picker is hidden; with several countries in
    scope it shows one group per country (see :func:`peer_groups`). Custom mode shows one
    picker PER MARKET, each holding the carriers that actually write there under the
    current filters — never the whole database and never the subject itself. The Peers
    table is governed, so a custom dataset has no existing group and is told to pin its own.
    """
    carrier = (selected or {}).get("carrier")
    country = (selected or {}).get("country")
    opts = carriers_in_scope(selected, record)
    shown = {str(o.get("value", "")).lower() for o in opts}
    hidden = {"display": "none"}
    groups = custom_peer_groups(selected, record, chosen)
    switchable = mode == "custom" and bool(carrier) and record is None and len(groups) > 1
    # Several markets on governed data: each market gets its own Existing | Custom switch,
    # so re-picking peers for two of four countries keeps the Peers table for the rest.
    existing = dict(peer_groups("gpr", carrier, selected, record)) if switchable else None
    picker = A.custom_peer_picker(groups, existing=existing, modes=modes)

    if mode == "custom":
        note = (f"Pick at least {A.MIN_CUSTOM_PEERS} carriers in each Custom market, or "
                f"switch a market to Existing to keep its Peers-table group. The deck shows "
                f"the aggregate only, never a name." if switchable else
                f"Pick at least {A.MIN_CUSTOM_PEERS} carriers per market — the deck shows "
                f"the aggregate only, never a name." if len(groups) > 1 else
                f"Pick at least {A.MIN_CUSTOM_PEERS} carriers to benchmark against — the "
                f"deck shows the aggregate only.")
        return picker, {}, A.peer_set_body((), note)
    if not carrier:
        return picker, hidden, A.peer_set_body((), "Select a carrier to see its existing peers.")
    if record is not None:
        return picker, hidden, A.peer_set_body(
            (), "Your data has no governed peer group — switch to Custom peers to benchmark.",
            tone="warn",
        )
    countries = _as_tuple(country)
    if len(countries) > 1:
        existing = peer_groups("gpr", carrier, selected, record)
        if not any(members for _, members in existing):
            return picker, hidden, A.peer_set_body(
                (), f"No peer group exists for {carrier} in these markets — switch to "
                    f"Custom peers.", tone="warn")
        return picker, hidden, A.peer_set_body(
            groups=existing,
            note="One peer group per market, from the Peers table — each country page "
                 "benchmarks against its own.")

    members = peer_members("gpr", carrier, country=_hashable(country))
    if not members:
        return picker, hidden, A.peer_set_body(
            (), f"No peer group exists for {carrier} — switch to Custom peers.", tone="warn",
        )
    # The Peers table is scope-free, so a listed peer may write nothing in the
    # chosen country/product scope. Show who counts, and name who drops out.
    in_scope = [m for m in members if str(m).lower() in shown]
    absent = [m for m in members if str(m).lower() not in shown]
    if not in_scope:
        return picker, hidden, A.peer_set_body(
            members, "None of these peers write in the current scope — widen the "
                     "filters or switch to Custom peers.", tone="warn",
        )
    note = f"{len(in_scope)} peer{'s' if len(in_scope) > 1 else ''} from the Peers table."
    if absent:
        note += f" Not writing in this scope: {', '.join(absent)}."
    return picker, hidden, A.peer_set_body(in_scope, note)


# ── the survey selections ────────────────────────────────────────────────────
#
# The survey book keeps its own carrier vocabulary, so the deck resolves the premium
# subject into it (``studio.template_fill.survey.identity``). The author is the one who can
# see both lists, so Setup shows the match it found and lets them override it — and pins
# survey peers in the same vocabulary, because a peer set pinned on the premium side names
# carrier groups this book has never heard of.

_SURVEY_HIDDEN = {"display": "none"}


def _survey_result():
    """A bare result the survey lookups can run against — they need only the engine.

    Studio's own engine, explicitly (the one every other panel on this form queries), and
    always the GOVERNED one: the survey book is not something a user uploads, so an
    uploaded dataset is answered before we get here.
    """
    from studio.compute import OverallResult
    from studio.data import get_engine

    return OverallResult(subject=None, flow="survey", engine=get_engine())


def _on_survey_basis(basis) -> bool:
    from studio.compute import DATA_BASIS_WITH_SURVEY

    return str(basis or "") == DATA_BASIS_WITH_SURVEY


def changed_ids() -> set:
    """Which controls fired this callback — a filter's ``col`` for the pattern-matched ones.

    The survey panel needs this because "the author chose this carrier" and "the form
    matched it last time round" arrive as the SAME value in a ``State``. Only the trigger
    tells them apart, and without it a match made for one carrier outlived the carrier: pick
    Zurich, then pick AIG, and the survey panel still said Zurich.
    """
    try:
        from dash import ctx

        triggered = ctx.triggered_prop_ids or {}
    except Exception:  # noqa: BLE001 — called outside a callback (tests, first render)
        return set()
    out = set()
    for ident in triggered.values():
        if isinstance(ident, dict):
            if ident.get("type") == "studio-filter":
                out.add(str(ident.get("col")))
        else:
            out.add(str(ident))
    return out


def survey_panel_state(selected: dict, basis: str, pinned_carrier, record, *,
                       keep_pin: bool = True):
    """``(section style, carrier options, carrier value, note)`` for SURVEY CARRIER.

    The carrier list is the survey book's own, narrowed to the countries in scope. The
    value is what the author pinned, else the match the deck would make on its own — shown
    rather than hidden, so a wrong match is visible BEFORE the deck is built.

    ``keep_pin=False`` throws the pin away and matches afresh. The caller passes it when the
    SUBJECT carrier is what changed: a pin is an override of the match for one carrier, and
    it means nothing once the deck is about a different one.
    """
    from studio.template_fill.survey import identity

    if not _on_survey_basis(basis):
        return _SURVEY_HIDDEN, [], None, A.survey_note("")
    if record is not None:
        return {}, [], None, A.survey_note(
            "The survey book is governed data — an uploaded dataset has no survey pages.",
            tone="warn")

    carrier = (selected or {}).get("carrier")
    countries = (selected or {}).get("country")
    result = _survey_result()
    names = _safe_survey(identity.carrier_options, result, _as_tuple(countries))
    options = [{"label": n, "value": n} for n in names]
    if not names:
        return {}, [], None, A.survey_note(
            "No survey book for this scope — the survey pages will be skipped.", tone="warn")

    value = pinned_carrier if (keep_pin and pinned_carrier in names) else None
    if value is None and carrier:
        from dataclasses import replace

        value = _safe_survey(identity.resolve_carrier,
                             replace(result, subject=str(carrier)), _as_tuple(countries))
    return {}, options, value, _survey_note_for(carrier, value)


def survey_peer_group(result, carrier: str, country: str) -> list:
    """One market's survey peer group, in the SURVEY book's own names (``""`` = every market).

    ``Peers.Carrier`` scoped to ``Country`` — the survey flow's own ``peer_columns``
    (``core/registry/flows.yaml``). NOT ``Carrier_Group``: that is the premium key, and it
    groups entities this book records separately, so looking a group up here returns either
    nothing or another carrier's peers. Names the book does not survey in this market are
    dropped, since they cannot be ranked there.
    """
    from studio.data import peer_members
    from studio.template_fill.survey import identity

    surveyed = set(_safe_survey(identity.carrier_options, result, (country,)) or ())
    members = _safe_peers(peer_members, "survey", str(carrier), country=(str(country),)) or []
    return [str(m) for m in members if str(m) in surveyed and str(m) != carrier]


def survey_peer_state(selected: dict, basis: str, survey_carrier, chosen, record, *,
                      keep_choice: bool = True):
    """``([(country, options, peers)], read-out)`` for SURVEY PEERS — from the Peers table.

    The same promise the premium peer panel makes: the author sees the group the deck WILL
    rank against before generating it, and can edit it. Showing it is the fix for a panel
    that started empty and therefore said nothing about which peers the survey page used.

    Each market gets its OWN group, pre-filled, offering only the carriers the book surveys
    there. One flat dropdown could pin a single set for the whole run, so it had to be left
    empty when several countries were in scope — pre-filling the union would have ranked
    Japan's page against Singapore's peers. Per market there is a right answer everywhere,
    so every market shows one. Clearing a market falls back to that market's own group
    (:func:`studio.template_fill.survey.facts._peer_carriers`).

    ``chosen`` is ``{country: [peer…]}`` from the form. ``keep_choice=False`` discards it —
    the caller passes it when the carrier changed, because a peer group belongs to the
    carrier it was chosen for.
    """
    from studio.template_fill.survey import identity

    if not _on_survey_basis(basis) or record is not None or not survey_carrier:
        return [], A.peer_set_body()
    result = _survey_result()
    countries = _as_tuple((selected or {}).get("country")) or ("",)
    chosen = chosen if keep_choice else {}

    groups, filled = [], []
    for country in countries:
        names = _safe_survey(identity.carrier_options, result, (country,) if country else ())
        options = [{"label": n, "value": n} for n in (names or ()) if n != survey_carrier]
        offered = {o["value"] for o in options}
        kept = _kept((chosen or {}).get(country), offered)
        group = survey_peer_group(result, str(survey_carrier), country)
        groups.append((country, options, kept or group))
        filled.append((country, group))

    if not any(peers for _, _o, peers in groups):
        where = "these markets" if len(countries) > 1 else "this scope"
        return groups, A.peer_set_body(
            (), f"No survey peer group for {survey_carrier} in {where} — pick peers, or "
                f"each page ranks it against every carrier surveyed there.", tone="warn")
    if len(groups) > 1:
        return groups, A.peer_set_body(
            groups=[(c, peers) for c, _o, peers in groups],
            note="One peer group per market, from the Peers table — each survey page "
                 "benchmarks against its own. Edit a market to override just that page.")

    _country, _options, peers = groups[0]
    source = "the Peers table" if list(peers) == list(filled[0][1]) else "your selection"
    return groups, A.peer_set_body(peers, _peer_count(len(peers), source))


# ── reading the per-market pickers back off the form ─────────────────────────


def peers_by_country(ids, values) -> dict:
    """``{country: [peer…]}`` from the pattern-matched pickers (empty markets dropped)."""
    out = {}
    for ident, value in zip(ids or [], values or []):
        chosen = [str(p) for p in (value or []) if p]
        if chosen:
            out[str((ident or {}).get("country") or "")] = chosen
    return out


def picker_markets(ids) -> list:
    """The markets the form is currently showing a picker for, in form order."""
    return [str((ident or {}).get("country") or "") for ident in (ids or [])]


def market_modes(ids, values) -> dict:
    """``{country: "existing" | "custom"}`` from the per-market switches on the form."""
    return {str((ident or {}).get("country") or ""): str(value or A.PEER_CUSTOM)
            for ident, value in zip(ids or [], values or [])}


def peer_mode_rows(peer_mode, markets: Sequence[str], modes: dict) -> list:
    """``[(country, mode)]`` — which peers each market on the form will benchmark against.

    The panel's top switch decides first: "existing" means the Peers table everywhere. In
    "custom", a market keeps its own switch (Custom when it has none — a single market, or
    a custom dataset with no governed group to fall back to).
    """
    if peer_mode != "custom":
        return [(m, A.PEER_EXISTING) for m in markets]
    return [(m, A.PEER_EXISTING if (modes or {}).get(m) == A.PEER_EXISTING else A.PEER_CUSTOM)
            for m in markets]


def custom_market_pins(peer_mode, picker_ids, picker_vals, modes: dict) -> tuple:
    """``(by_country, custom markets)`` — the pins Generate sends, and the markets they cover.

    A market switched to Existing is left OUT of ``by_country``: every consumer
    (``scope_to_country``, the executive summary's ``resolve_peer_set``) then resolves that
    market's own Peers-table group, exactly as a run with no custom peers would.
    """
    rows = peer_mode_rows(peer_mode, picker_markets(picker_ids), modes)
    custom = [m for m, mode in rows if mode == A.PEER_CUSTOM]
    pins = peers_by_country(picker_ids, picker_vals)
    return {m: p for m, p in pins.items() if m in custom}, custom


def overall_peers(by_country: dict, selected: dict, markets: Sequence[str], record) -> list:
    """The overall block's benchmark: the custom pins, plus the governed group of every
    market switched to Existing — so a mixed run benchmarks the whole selection, not just
    the markets the author re-picked. ``[]`` when nothing was pinned (Peers table as before).
    """
    if not by_country:
        return []
    carrier = (selected or {}).get("carrier")
    existing = [m for m in markets if m not in by_country]
    groups = dict(peer_groups("gpr", carrier, selected, record)) if carrier and existing else {}
    pins = {m: by_country.get(m) or [str(p) for p in groups.get(m) or []] for m in markets}
    return flatten_peers({**by_country, **pins})


def flatten_peers(by_country: dict) -> list:
    """Every pinned peer across the markets, de-duplicated, in form order.

    The overall block reports on the whole selection, so it benchmarks against the whole
    pinned field; the per-country blocks narrow back to their own market.
    """
    out = []
    for chosen in (by_country or {}).values():
        out.extend(p for p in chosen if p not in out)
    return out


def short_markets(by_country: dict, *, countries: Sequence[str] = ()) -> list:
    """The markets whose custom peer set is under the minimum — ``[]`` when all are fine.

    A market with NO picker answer at all counts as short: an empty selection is what an
    author sees before they choose, and it must not build a deck with no benchmark.
    """
    keys = [str(c) for c in countries] or list((by_country or {}).keys()) or [""]
    return [c for c in keys
            if len([p for p in ((by_country or {}).get(c) or []) if p]) < A.MIN_CUSTOM_PEERS]


def _short_peer_warning(short: Sequence[str]):
    """The red "pick more peers" line Generate refuses with, naming the thin markets."""
    from dash import html

    named = [c for c in short if c]
    where = f" ({', '.join(named)})" if len(named) > 1 else (f" for {named[0]}" if named else "")
    return html.Span(f"{A.MIN_PEERS_MESSAGE}{where}.", className="qs-map-hint warn")


def _no_pages_warning():
    """The refusal for a deck with every page unticked."""
    from dash import html

    return html.Span("Tick at least one page in “What’s in your QBR” — "
                     "a deck with no pages is not a deck.", className="qs-map-hint warn")


def _peer_count(count: int, source: str) -> str:
    return f"{count} peer{'s' if count != 1 else ''} from {source}."


def _safe_peers(fn, *args, **kwargs):
    """A peer lookup must never take the Setup form down with it."""
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 — a form that still renders beats a blank page
        log.warning("survey peers: lookup failed: %s", exc)
        return []


def _survey_note_for(carrier, matched):
    """How the survey identity was resolved, in one line the author can act on."""
    if not carrier:
        return A.survey_note("Select a carrier to match it against the survey book.")
    if matched is None:
        return A.survey_note(
            f"{carrier} could not be matched in the survey book — pick the surveyed "
            f"carrier, or the survey pages will be skipped.", tone="warn")
    if str(matched).strip().lower() == str(carrier).strip().lower():
        return A.survey_note(f"Surveyed as {matched}.")
    return A.survey_note(f"{carrier} is surveyed as {matched} — change it if that is wrong.")


def _safe_survey(fn, *args):
    """A survey lookup must never take the Setup form down with it."""
    try:
        return fn(*args)
    except Exception as exc:  # noqa: BLE001 — a form that still renders beats a blank page
        log.warning("survey panel: %s failed: %s", getattr(fn, "__name__", fn), exc)
        return () if fn.__name__ == "carrier_options" else None


def _as_tuple(value):
    if isinstance(value, (list, tuple, set)):
        return tuple(str(v) for v in value if v not in BLANK)
    return (str(value),) if value not in BLANK else ()


def _hashable(value):
    """A selection in a form a cache key accepts (Dash hands multi-selects over as lists)."""
    return tuple(value) if isinstance(value, list) else value


def scope_preview_body(selected: dict, record, period: Optional[dict] = None, *,
                       excluded: tuple[str, ...] = ()):
    """The live headline tiles for the current filters (empty until a carrier is picked).

    ``period`` is the selection's period keys (:func:`period_selection`). On the calendar
    basis the tiles come from the filter rollup as they always did; on R12M or a date range
    they come from the run's working book when its slice is on disk — and a slice is started
    in the background when it is not, so the NEXT look (and the deck) finds it ready.

    ``excluded`` is the carrier's unticked entities (Carrier name). The rollup knows only
    groups, so with any unticked the tiles come from the working book, as the deck will.
    """
    if not (selected or {}).get("carrier"):
        return A.scope_preview_empty()
    key = tuple(sorted((c, _hashable(v)) for c, v in selected.items()))
    period_key = tuple(sorted((period or {}).items()))
    try:
        if period_key or excluded:
            items = _period_scope_figures(key, record.dataset_id if record else None,
                                          period_key, tuple(excluded))
        else:
            items = _scope_figures(key, record.dataset_id if record else None)
    except Exception as exc:  # noqa: BLE001 — preview is best-effort, never blocks Setup
        log.warning("scope preview failed: %s", exc)
        return A.scope_preview_empty("Preview unavailable for this scope.")
    return A.scope_preview_card(items) if items else A.scope_preview_empty()


@lru_cache(maxsize=256)
def _scope_figures(key: tuple, dataset_id):
    """The preview's four figures, cached per scope.

    A total and a market rank that are pure functions of the selection, so revisiting a
    scope — which happens constantly while a user tries filter combinations — costs nothing
    the second time. Both come from the pre-aggregated rollup (:mod:`studio.scope`), so the
    first visit to a scope does not scan the fact table either.
    """
    from studio.compute import _CARRIER_COL, _resolve_filters, has_quarter_column
    from studio.dataset.source import dataset_engine
    from studio.page.format import money
    from studio.scope import scope_figures

    filters = {c: (list(v) if isinstance(v, tuple) else v) for c, v in key}
    eng = dataset_engine(dataset_id) if dataset_id else engine
    resolved = _resolve_filters(filters, has_quarter=has_quarter_column(eng))
    subject = resolved.get(_CARRIER_COL)
    figures = scope_figures(resolved, flow="gpr", engine=eng, dataset_id=dataset_id)

    country = filters.get("country")
    n_countries = len(country) if isinstance(country, (list, tuple)) else (1 if country else "All")
    return (
        {"label": "Total GWP", "value": money(figures.total), "sub": str(subject)},
        {"label": "Market rank", "value": figures.rank_rendered},
        {"label": "Countries", "value": str(n_countries)},
        {"label": "Period", "value": period_label(filters)},
    )


def _period_scope_figures(key: tuple, dataset_id, period_key: tuple, excluded: tuple = ()):
    """The preview tiles on an R12M / date-range basis — from the working book when ready.

    Not ``lru_cache``d like the calendar path: whether the slice is ready changes while the
    author works, and a cached "not ready yet" would pin the calendar figures on screen.
    Unticked entities (``excluded``) are left out of the book exactly as Generate leaves them.
    """
    from studio import period as P
    from studio.book import book_spec, open_book, prefetch
    from studio.compute import _CARRIER_COL, _resolve_filters, has_quarter_column
    from studio.dataset.source import dataset_source
    from studio.page.format import money
    from studio.scope import scope_figures

    filters = {c: (list(v) if isinstance(v, tuple) else v) for c, v in key}
    selection = {"filters": filters, **dict(period_key), E.SELECTION_KEY: list(excluded)}
    spec = book_spec(selection)
    source = dataset_source(dataset_id) if dataset_id else engine
    if not prefetch(source, spec, wait=8.0):
        window = P.window_for(spec.choice, latest=latest_month(dataset_id),
                              year_pin=spec.year_pin)
        if spec.choice.is_plain_ytd:
            return _ytd_scope_figures(key, dataset_id, window)
        calendar = list(_scope_figures(key, dataset_id))
        calendar[-1] = {"label": "Period", "value": period_label(filters),
                        "sub": _not_ready_note(window, spec)}
        return tuple(calendar)
    book = open_book(source, spec)
    resolved = _resolve_filters(P.row_filters(filters, book.window),
                                has_quarter=has_quarter_column(book.engine))
    resolved = P.pin_period_year(resolved, book.window)
    figures = scope_figures(resolved, flow="gpr", engine=book.engine, rollup=False)
    label = book.window.label() if book.window else period_label(filters)
    subject = str(resolved.get(_CARRIER_COL))
    if excluded:
        subject += f" · {len(excluded)} {'entity' if len(excluded) == 1 else 'entities'} left out"
    return (
        {"label": "Total GWP", "value": money(figures.total), "sub": subject},
        {"label": "Market rank", "value": figures.rank_rendered},
        _scope_figures(key, dataset_id)[2],
        {"label": "Period", "value": label},
    )


def _ytd_scope_figures(key: tuple, dataset_id, window):
    """The tiles for a plain YTD straight from the rollup, while no working book is ready.

    The Quarter filter is read as Q1 through the last picked quarter, so "2025 · Q2" counts
    January to June: the months the deck's YTD window keeps. With no quarter the year's
    own data already runs to its latest month, which is what YTD reports.
    """
    from studio.quarter_period import quarters_to_date

    filters = dict(key)
    if filters.get("quarter") not in BLANK:
        filters["quarter"] = _hashable(list(quarters_to_date(filters["quarter"])))
    tiles = list(_scope_figures(tuple(sorted(filters.items())), dataset_id))
    plain = {c: (list(v) if isinstance(v, tuple) else v) for c, v in key}
    tiles[-1] = {
        "label": "Period",
        "value": window.label() if window else period_label(plain),
    }
    return tuple(tiles)


def _not_ready_note(window, spec) -> str:
    """Why the tiles still show calendar totals while a period basis is chosen."""
    if window is None:
        return "Calendar totals"
    if not (spec.countries or spec.regions):
        return f"Calendar totals — pick a market to preview {window.label()}"
    return f"Calendar totals — preparing {window.label()}"


def period_label(filters: dict) -> str:
    """The reporting period the figures beside it are for — "2025 · Q3", "2024, 2025", "All".

    The tile used to say YEAR, which stopped being the whole answer the moment Setup could
    pin a quarter: a card reading "2025" over a Q3 total describes a year the deck does not
    report on.
    """
    years = _listed(filters.get("year"))
    quarters = _listed(filters.get("quarter"))
    period = ", ".join(years) if years else "All"
    return f"{period} · {', '.join(quarters)}" if quarters else period


def period_selection(basis, date_from, date_to) -> dict:
    """The selection's period keys — only what differs from "nothing selected".

    Omitting the defaults keeps a no-basis selection byte-identical to one saved before
    the toggle existed, so every cached build keyed on the old selection still matches.
    With no basis chosen the month picker's dates are not sent: the Year / Quarter filters
    are the whole answer.
    """
    out = {}
    if not basis or basis == "calendar":
        return out
    out["period_basis"] = str(basis)
    if date_from:
        out["date_from"] = str(date_from)[:10]
    if date_to:
        out["date_to"] = str(date_to)[:10]
    return out


def period_note_text(selection: dict, record) -> str:
    """The Setup form's "this deck reports …" sentence for the current answers."""
    from studio import period as P

    choice = P.period_choice(selection)
    pin = P.year_pin((selection.get("filters") or {}).get("year"))
    return P.describe(choice, latest=latest_month(record.dataset_id if record else None),
                      year_pin=pin)


def latest_month(dataset_id: Optional[str]):
    """``(year, month)`` of the latest billing — the uploaded dataset's, else the warehouse's.

    Never scans the warehouse from a callback (``wait=False``): until the startup warm-up
    has read it, the sentence names the rule rather than the month.
    """
    if dataset_id:
        from studio.dataset.source import dataset_latest_month

        try:
            return dataset_latest_month(dataset_id)
        except Exception:  # noqa: BLE001 - the sentence degrades, the form does not
            return None
    from studio.data import period_profile

    latest = (period_profile("gpr", wait=False) or {}).get("latest")
    return tuple(latest) if latest else None


def _listed(value) -> list:
    """A form value as a sorted list of non-empty strings."""
    values = value if isinstance(value, (list, tuple, set)) else (value,)
    return sorted(str(v).strip() for v in values if str(v or "").strip())


def _busy(flag: str):
    """``running=`` for a Setup callback: raise ``flag`` while it works, drop it after.

    The Studio overlay watches every flag at once, so a change answered by several
    callbacks stays covered until the last of them finishes (:mod:`ui.shell.busy`).
    """
    return busy_running(flag)


def _generation_blocked(dataset_store, record):
    """The block reason as a rendered warning, or None when generation may run."""
    from dash import html

    reason = generation_block_reason(dataset_store, record)
    return html.Span(reason, className="qs-map-hint warn") if reason else None


def _register_busy_overlay(app):
    """Drive the ONE Studio overlay from every Studio busy flag at once.

    Registered from here because Setup owns most of the flags, but the scope covers the
    whole pane: a mode switch, a Data-page upload, Review's re-validate and Export raise
    the same overlay (:mod:`studio.page.authoring.busy`).
    """
    register_busy(app, A.STUDIO_BUSY)


# What ``start_generate`` returns when it will not start a build: no job, no poll, no
# progress panel, no spinner — only the message, which each refusal fills in for itself.
_REFUSED = (no_update, None, True, "", no_update, no_update)


def _failed(state: dict) -> dict:
    """The build's state, with an error the author can act on.

    A build that raised already carries one. A build that finished cleanly but
    produced no document has nothing to show and no message either, which is the
    case that used to fail silently — so it gets one here.
    """
    if state.get("error"):
        return state
    return {**state, "error": "the build produced no slides — check the selection's "
                              "carrier and filters, then try again"}


# What turns the optional deck agents back ON. There is deliberately no value that turns
# them off individually: they are one enhancement, and four switches for one idea is four
# ways to end up in a state nobody meant to be in.
_STORY_AGENTS_ON = {"on", "1", "true", "yes"}


def _story_agents_enabled() -> bool:
    """Whether this run should also spend model calls restructuring the on-screen deck.

    OFF by default. The deliverable is the assembled template deck, and the selection,
    story, layout and critic agents rework the *preview* — four sequential calls before
    a single word of the deliverable's commentary is written. This is the plan's
    "AI commentary required" / "AI story enhancement" split: the commentary flag above
    is not affected by this one in either direction.
    """
    import os

    return (os.getenv("STUDIO_STORY_AGENTS", "") or "").strip().lower() in _STORY_AGENTS_ON


def slides_from_form(ids, values) -> DeckSlides:
    """The page checkboxes read back as a :class:`DeckSlides` — what is UNTICKED.

    Excluded rather than included, so a template that grows a page later grows the deck
    (:mod:`studio.template_fill.deck_slides`) instead of quietly dropping it out of every
    saved selection.
    """
    excluded: dict = {}
    for ident, on in zip(ids or [], values or []):
        if on:
            continue
        axis = str((ident or {}).get("axis") or "")
        # A folded run of identical pages ticks as one: its idx is "0,1,2,3".
        raw = str((ident or {}).get("idx") if (ident or {}).get("idx") is not None else 0)
        excluded.setdefault(axis, []).extend(int(p) for p in raw.split(",") if p.strip())
    return DeckSlides(excluded)


def register_setup(app):
    """Wire the Generate + scope-preview callbacks onto ``app``."""
    _register_busy_overlay(app)
    register_period_picker(app)
    register_setup_summary(app)
    # The page thumbnails the include/exclude panel hovers are rendered from the fixed
    # templates and cached on disk, so this is a one-off per machine. On a background
    # thread because it opens PowerPoint, and nothing on the page waits for it: a row
    # with no thumbnail yet still ticks, and picks one up on its next repaint.
    slide_previews.warm_async()

    @app.callback(
        Output("qs-selection", "data"),
        Output("qs-gen-job", "data"),
        Output("qs-gen-poll", "disabled"),
        Output("studio-gen-progress", "children"),
        Output("qs-generating", "data"),
        Output("studio-setup-msg", "children"),
        Input("studio-generate", "n_clicks"),
        State({"type": "studio-filter", "col": ALL}, "value"),
        State({"type": "studio-filter", "col": ALL}, "id"),
        State({"type": "studio-cut", "name": ALL}, "value"),
        State({"type": "studio-cut", "name": ALL}, "id"),
        State("studio-peer-mode", "value"),
        State({"type": "studio-peer-custom", "country": ALL}, "value"),
        State({"type": "studio-peer-custom", "country": ALL}, "id"),
        State({"type": "studio-peer-market-mode", "country": ALL}, "value"),
        State({"type": "studio-peer-market-mode", "country": ALL}, "id"),
        State("studio-audience", "value"),
        State("studio-commentary-style", "value"),
        State("qs-slides", "data"),
        State("studio-data-basis", "value"),
        State("studio-survey-carrier", "value"),
        State({"type": "studio-survey-peer", "country": ALL}, "value"),
        State({"type": "studio-survey-peer", "country": ALL}, "id"),
        State("qs-dataset", "data"),
        State("qs-gen-job", "data"),
        State("studio-period-basis", "value"),
        State("studio-period-dates", "data"),
        State("studio-deliverable", "value"),
        State("studio-carrier-names", "value"),
        State("studio-carrier-names", "options"),
        State("qs-carrier-names", "data"),
        prevent_initial_call=True,
    )
    def start_generate(n, fvals, fids, cut_vals, cut_ids, peer_mode, peer_vals, peer_ids,
                       market_mode_vals, market_mode_ids, audience, style, slide_store, data_basis,
                       survey_carrier, survey_peer_vals, survey_peer_ids, dataset_store,
                       running_job, period_basis=None, period_dates=None, report=None,
                       carrier_names=None, carrier_name_opts=None, carrier_memory=None):
        """Read the form, refuse what we must, and start the build in its own thread.

        Returns in milliseconds either way: what comes back is the job to follow, not the
        deck. ``poll_generate`` below is what turns a finished build into a canvas.
        """
        if not n:
            return _REFUSED
        # A second click while a build is in flight must leave the FIRST one alone: the
        # ordinary refusal clears the job id and stops the poll, which would orphan a
        # thread that is minutes into the deck the author is waiting for.
        in_flight = jobs.get_job(running_job)
        if in_flight is not None and not in_flight.snapshot()["done"]:
            return (no_update,) * 5 + ("A deck is already being built.",)
        from studio.dataset.source import dataset_in_use

        filters = {i["col"]: v for i, v in zip(fids or [], fvals or []) if v not in BLANK}
        cuts = [i["name"] for i, v in zip(cut_ids or [], cut_vals or []) if v]
        # Custom peers apply directly: the authoring Setup has no ANALYSES
        # checkboxes, so gating on a "peer_average" cut left the panel dead —
        # peer benchmarks in the filled template use this pinned set (or the
        # Peers table when the mode is "existing").
        # A market switched to Existing keeps its Peers-table group and is left out.
        by_country, custom = custom_market_pins(peer_mode, peer_ids, peer_vals,
                                                market_modes(market_mode_ids, market_mode_vals))
        # Every CUSTOM market on the form is checked, not just the ones with an answer: a
        # run over two countries with peers pinned in one of them is exactly the case a
        # check over the answers alone would wave through.
        short = short_markets(by_country, countries=custom) if custom else []
        if short:
            return (*_REFUSED[:-1], _short_peer_warning(short))
        # Carrier name narrows the subject's premium only; the group stays the subject.
        if E.nothing_chosen(carrier_name_opts, carrier_names):
            return (*_REFUSED[:-1], E.NO_ENTITY_MESSAGE)
        entity_memory = carrier_name_memory(filters.get("carrier"), carrier_name_opts,
                                            carrier_names, carrier_memory)
        peers = overall_peers(by_country, filters, picker_markets(peer_ids),
                              dataset_in_use(dataset_store)) or None
        survey_by_country = peers_by_country(survey_peer_ids, survey_peer_vals)
        # A submitted custom dataset pins its id into the selection: every cached
        # build (deck / tdoc / assembled) then keys and computes on THAT data.
        record = dataset_in_use(dataset_store)
        blocked = _generation_blocked(dataset_store, record)
        if blocked:
            return (*_REFUSED[:-1], blocked)
        # Which template pages the deck carries, straight off "What's in your QBR".
        # An author who unticked EVERY page has asked for no deck at all, which is a
        # refusal rather than an empty file.
        #
        # Asked of ``deck_axes`` rather than of the selection alone, because the two differ
        # in exactly the case this guard exists for: the Carrier Survey block is gated by
        # the DATA BASIS, so on a premium run it is never unticked (its rows are not on
        # screen) and a selection with everything else off still looked like a deck.
        slides = DeckSlides.from_store(slide_store)
        exec_summary = DV.is_exec_summary(report)
        if not exec_summary and not A.deck_axes(data_basis, slides):
            return (*_REFUSED[:-1], _no_pages_warning())
        selection = {
            # Which deliverable: the full QBR, or the Carrier Executive Summary
            # (``studio.exec_summary``). The rest of the selection serves either.
            "report": DV.REPORT_EXEC_SUMMARY if exec_summary else DV.REPORT_QBR,
            "filters": filters,
            # The carrier group's entities the author unticked in Carrier name. Their rows
            # leave the working book (studio.book), so the premium counts only the entities
            # kept, while ``filters["carrier"]`` — the deck's name and its peer key — stays
            # the group. ``None`` when every entity counts.
            E.SELECTION_KEY: E.selection_exclusions(filters.get("carrier"), entity_memory),
            # The breakdown control was removed from Setup; the deck keeps the deterministic
            # default breakdowns so the on-screen DeckSpec still has its sections.
            "breakdowns": BREAKDOWNS,
            "cuts": cuts,
            "peers": peers,
            # …and the same pin market by market. The overall block benchmarks against the
            # union above; each country block narrows to its own market's set
            # (``studio.template_fill.bindings.scope_to_country``), because a peer group
            # chosen for Singapore says nothing about Japan.
            "peers_by_country": by_country or None,
            "audience": audience or DEFAULT_AUDIENCE,
            "meeting_length": "standard",
            "style": style or "balanced",
            # AI assist is no longer a Setup control — the narrative IS the deck, and the
            # commentary is faithfulness-verified against the same facts either way.
            "ai": True,
            # …but the OPTIONAL deck agents (selection, story, layout, critic) are a
            # separate switch, and default OFF. They restructure the on-screen DeckSpec,
            # which is not the deliverable — the assembled template deck is — so every
            # Generate was paying four extra sequential model calls to rework a preview.
            # Turning them off must never turn commentary off, which is exactly why the
            # two flags are two flags. ``STUDIO_STORY_AGENTS=on`` brings them back.
            "ai_story": _story_agents_enabled(),
            # The author's page selection, as ``{axis: [excluded slide index…]}``. It is
            # what decides which sub-decks are assembled and which pages each one keeps
            # (``studio.template_fill.deck_slides``), and it rides in the selection so
            # every cached build re-keys when the author changes their mind.
            "slides": slides.as_store(),
            "template_path": _fallback_template_path(slides),
            # Which books the deck draws on ("premium" | "premium_survey"). Carried into
            # every cached build so a change re-keys them (see A.DATA_BASIS_OPTIONS).
            "data_basis": data_basis or A.DATA_BASIS_DEFAULT,
            # Who the subject and its peers are IN THE SURVEY BOOK. Both are the author's
            # override of the match the deck would make itself; absent, it resolves them
            # (studio.template_fill.survey.identity).
            "survey_carrier": survey_carrier or None,
            "survey_peers": flatten_peers(survey_by_country) or None,
            "survey_peers_by_country": survey_by_country or None,
            "dataset_id": record.dataset_id if record else None,
            # …and its revision, so re-shaping or re-mapping the SAME dataset re-keys
            # every cached build. Without it, fixing a mapping and generating again
            # re-served the deck built from the mapping that was wrong.
            "dataset_rev": (dataset_store or {}).get("rev") if record else None,
            # The reporting period (studio.period): what "this year" means for every
            # figure. Rides in the selection so switching it re-keys every cached build.
            **period_selection(period_basis, *date_keys(period_dates)),
        }
        job = jobs.start_build(selection)
        return selection, job.job_id, False, A.generate_progress(job.snapshot()), n, ""

    @app.callback(
        Output("qs-doc", "data", allow_duplicate=True),
        Output("qs-tdoc", "data", allow_duplicate=True),
        Output("qs-view", "data", allow_duplicate=True),
        Output("qs-gen-poll", "disabled", allow_duplicate=True),
        Output("studio-gen-progress", "children", allow_duplicate=True),
        Input("qs-gen-poll", "n_intervals"),
        State("qs-gen-job", "data"),
        prevent_initial_call=True,
    )
    def poll_generate(_ticks, job_id):
        """One tick of a running build: repaint its progress, and land it when it finishes.

        Both document stores are written ONCE, on the tick the build completes, and
        together with the jump to the canvas — so the canvas is never asked to render a
        half-written deck, and the deck it renders is always this build's.

        **A finished build always replaces the canvas.** It used to return
        ``no_update`` for the document stores when the build errored or produced
        nothing, which left the PREVIOUS deck on screen looking like the new one —
        the author saw a stale deck, clicked Generate again, and the second (now
        cache-warm) run landed. A build that produced nothing now CLEARS the canvas
        and says why, so "the old deck is still showing" cannot happen silently.
        """
        job = jobs.get_job(job_id)
        if job is None:
            # No job behind this id. Two very different reasons, and reading them as one
            # is what made a lost build indistinguishable from a finished one.
            if jobs.was_handled(job_id):
                # Already delivered: the deck is on screen. Stop the poll and touch
                # nothing — blanking here would undo the delivery.
                return (no_update,) * 3 + (True, no_update)
            # Never delivered. ``jobs._JOBS`` lives in this process, so a restart while a
            # build was running takes the registry and the worker thread with it. The poll
            # used to stop silently here: no error, stores untouched, view still on Setup,
            # and the canvas quietly went on showing the PREVIOUS deck. Say so, and clear
            # the stale deck — an empty canvas that explains itself beats a full one
            # showing the wrong deck.
            log.warning("studio deck[%s] vanished before it landed — the app most likely "
                        "restarted mid-build; the job registry does not survive that",
                        job_id)
            return (None, None, {"mode": "setup", "idx": 0, "tab": "setup"}, True,
                    A.generate_progress({
                        "done": True, "retryable": True,
                        "error": "the build was interrupted before it finished — the app "
                                 "restarted while it was running. Press Generate again.",
                    }))
        state = job.snapshot()
        if not state["done"]:
            # Only the progress card moves while the build runs. Writing the poll's own
            # switch, or a document store, on every tick would re-render the whole shell
            # once a second for the length of a build.
            return (no_update,) * 3 + (no_update, A.generate_progress(state))

        docs = job.documents()
        produced = docs is not None and not docs.empty
        log.info(
            "studio deck[%s] landing: error=%r doc=%s tdoc=%s",
            state.get("job_id"), state.get("error"),
            bool(docs and docs.doc), bool(docs and docs.tdoc),
        )
        jobs.clear_job(job_id)

        if state["error"] or not produced:
            # Clear both stores and go back to Setup. An empty canvas that explains
            # itself beats a full one showing the wrong deck.
            return (None, None, {"mode": "setup", "idx": 0, "tab": "setup"},
                    True, A.generate_progress(_failed(state)))
        return (docs.doc, docs.tdoc, {"mode": "canvas", "idx": 0, "tab": "setup"},
                True, A.generate_progress(state))

    # A filter change used to fire THREE callbacks that each re-queried the warehouse. They
    # are now split by COST, not by panel:
    #
    #   * the form itself — options + peer panel — is answered from the cached filter cube,
    #     so it is a couple of milliseconds and needs no spinner;
    #   * the scope preview runs two real aggregates (a total and a market rank), which no
    #     cube can shortcut, so it stays a SEPARATE callback. The browser runs the two
    #     concurrently, and the slow one can never hold up the fast one — merging them made
    #     every dropdown wait on the rank query.
    @app.callback(
        Output({"type": "studio-filter", "col": ALL}, "options"),
        Output("studio-peer-custom-wrap-inner", "children"),
        Output("studio-peer-custom-wrap", "style"),
        Output("studio-peer-msg", "children"),
        Output("qs-filter-sig", "data"),
        Input({"type": "studio-filter", "col": ALL}, "value"),
        Input("studio-peer-mode", "value"),
        State({"type": "studio-filter", "col": ALL}, "id"),
        State({"type": "studio-peer-custom", "country": ALL}, "value"),
        State({"type": "studio-peer-custom", "country": ALL}, "id"),
        State({"type": "studio-peer-market-mode", "country": ALL}, "value"),
        State({"type": "studio-peer-market-mode", "country": ALL}, "id"),
        State("qs-dataset", "data"),
        State("qs-filter-sig", "data"),
        State("qs-form-token", "data"),
        running=_busy(A.BUSY_FORM),
    )
    def refresh_form(values, mode, ids, peer_vals, peer_ids, mode_vals, mode_ids,
                     dataset_store, signature, token):
        """Re-derive every dropdown's options and the peer panel — one cube pass.

        Only the FILTER lists that changed are sent back; the rest answer ``no_update``,
        which leaves the dropdown showing what it already has (:func:`changed_options`).

        The custom-peer pickers are rebuilt wholesale instead, because the SET of them is
        itself derived: add a country and a picker appears for it. What the author already
        chose per market is read back in and re-seeded, so a rebuild is not a reset.
        """
        from studio.dataset.source import dataset_in_use

        ids = ids or []
        selected = {i["col"]: v for i, v in zip(ids, values or []) if v not in BLANK}
        ticket = supersede.begin(selected)
        record = dataset_in_use(dataset_store)
        options = cascade_filter_options(selected, record)
        chosen = peers_by_country(peer_ids, peer_vals)
        picker, peer_style, peer_msg = peer_panel_state(
            selected, mode, record, options, chosen, market_modes(mode_ids, mode_vals))
        if supersede.stale(ticket, "option cascade"):
            raise PreventUpdate
        fresh, signature = changed_options(options, signature, token)
        return ([fresh.get(i["col"], no_update) for i in ids],
                picker, peer_style, peer_msg, signature)

    # Carrier name: its own callback, so the entity lookup never holds up the cascade.
    @app.callback(
        Output("studio-carrier-names", "options"),
        Output("studio-carrier-names", "value"),
        Output("studio-carrier-names", "disabled"),
        Output("studio-carrier-names", "placeholder"),
        Output("qs-carrier-names", "data"),
        Input({"type": "studio-filter", "col": ALL}, "value"),
        Input("studio-carrier-names", "value"),
        State({"type": "studio-filter", "col": ALL}, "id"),
        State("studio-carrier-names", "options"),
        State("qs-carrier-names", "data"),
        State("qs-dataset", "data"),
    )
    def refresh_carrier_names(values, chosen, ids, offered, memory, dataset_store):
        """Offer the chosen group's entities, every one ticked bar those unticked before.

        A tick or untick in the picker only updates the memory; any filter change (and the
        form mounting) re-derives the list from the data.
        """
        from studio.dataset.source import dataset_in_use

        selected = {i["col"]: v for i, v in zip(ids or [], values or []) if v not in BLANK}
        carrier = selected.get("carrier")
        if changed_ids() == {"studio-carrier-names"} and offered:
            return (no_update,) * 4 + (
                carrier_name_memory(carrier, offered, chosen, memory),
            )
        state = E.picker_state(
            carrier, carrier_name_options(selected, dataset_in_use(dataset_store)), memory
        )
        return state.options, state.value, state.disabled, state.placeholder, state.memory

    @app.callback(
        Output("studio-period-note", "children"),
        Output("qs6-period-meta", "data"),
        Input("studio-period-basis", "value"),
        Input("studio-period-dates", "data"),
        Input({"type": "studio-filter", "col": ALL}, "value"),
        State({"type": "studio-filter", "col": ALL}, "id"),
        State({"type": "studio-filter", "col": "year"}, "options"),
        State("qs-dataset", "data"),
    )
    def show_period(basis, dates, values, ids, year_options, dataset_store):
        """Say, in one sentence, which period every figure in the deck will cover —
        and tell the month picker which months the book actually holds."""
        from studio.dataset.source import dataset_in_use

        record = dataset_in_use(dataset_store)
        filters = {i["col"]: v for i, v in zip(ids or [], values or []) if v not in BLANK}
        selection = {"filters": filters, **period_selection(basis, *date_keys(dates))}
        latest = latest_month(record.dataset_id if record else None)
        meta = {"latest": list(latest) if latest else None,
                "first_year": PP.available_years(year_options)}
        try:
            detail = period_note_text(selection, record)
        except Exception:  # noqa: BLE001 - a sentence must never break the form
            log.exception("period note failed")
            return no_update, meta
        from studio import period as P

        short = PP.summary_line(PP.read_answer(dates), basis, latest,
                                P.year_pin(filters.get("year")), filters.get("quarter"))
        return A.period_note(short, tone="ttm" if basis == "r12m" else "", detail=detail), meta

    @app.callback(
        Output({"type": "studio-peer-custom", "country": ALL}, "value"),
        Input("qs6-peer-seed", "n_clicks"),
        State({"type": "studio-filter", "col": ALL}, "value"),
        State({"type": "studio-filter", "col": ALL}, "id"),
        State({"type": "studio-peer-custom", "country": ALL}, "id"),
        State({"type": "studio-peer-custom", "country": ALL}, "value"),
        State("qs-dataset", "data"),
        prevent_initial_call=True,
    )
    def seed_custom_peers(clicks, values, ids, picker_ids, picker_vals, dataset_store):
        """"Start from existing peers": each market's picker takes its Peers-table group."""
        from studio.dataset.source import dataset_in_use

        if not clicks:
            return [no_update] * len(picker_ids or [])
        selected = {i["col"]: v for i, v in zip(ids or [], values or []) if v not in BLANK}
        return seeded_peers(selected, picker_ids, picker_vals,
                            dataset_in_use(dataset_store))

    # The "at least five" check is its own tiny per-market callback: it is a function of ONE
    # picker's value, so MATCH answers only the market the author just touched — folding it
    # into refresh_form would rebuild every picker (and close the menu) on each pick.
    @app.callback(
        Output({"type": "studio-peer-min", "country": MATCH}, "children"),
        Input({"type": "studio-peer-custom", "country": MATCH}, "value"),
    )
    def check_peer_minimum(chosen):
        """The live "3 of 5 · 2 more needed" counter under one market's picker."""
        return A.peer_counter(chosen)

    # Each market's Existing | Custom switch, and the strip at the top of the panel that
    # says which markets use which peers. Pure view: no data is read here.
    @app.callback(
        Output({"type": "studio-peer-market-custom", "country": ALL}, "style"),
        Output({"type": "studio-peer-market-existing", "country": ALL}, "style"),
        Output({"type": "studio-peer-market", "country": ALL}, "className"),
        Output("studio-peer-summary", "children"),
        Input("studio-peer-mode", "value"),
        Input({"type": "studio-peer-market-mode", "country": ALL}, "value"),
        Input({"type": "studio-peer-custom", "country": ALL}, "id"),
        State({"type": "studio-peer-market-mode", "country": ALL}, "id"),
    )
    def show_market_modes(peer_mode, mode_vals, picker_ids, mode_ids):
        """Show each market's picker or its Peers-table group, and the summary pills."""
        modes = market_modes(mode_ids, mode_vals)
        views = [A.market_mode_style(modes.get(str(i["country"]), A.PEER_CUSTOM))
                 for i in (mode_ids or [])]
        rows = peer_mode_rows(peer_mode, picker_markets(picker_ids), modes)
        return ([v[0] for v in views], [v[1] for v in views], [v[2] for v in views],
                A.peer_mode_summary(rows))

    # The survey panel is its own callback, not part of refresh_form: it queries a DIFFERENT
    # book, and only on the survey basis, so folding it in would make every premium-only
    # filter change pay for a lookup it never uses.
    @app.callback(
        Output("studio-survey-section", "style"),
        Output("studio-survey-carrier", "options"),
        Output("studio-survey-carrier", "value"),
        Output("studio-survey-msg", "children"),
        Input({"type": "studio-filter", "col": ALL}, "value"),
        Input("studio-data-basis", "value"),
        State({"type": "studio-filter", "col": ALL}, "id"),
        State("studio-survey-carrier", "value"),
        State("qs-dataset", "data"),
        running=_busy(A.BUSY_FORM),
    )
    def refresh_survey(values, basis, ids, pinned, dataset_store):
        """Match the selected carrier into the survey book.

        A pin made for the PREVIOUS carrier is dropped: it was an override of that carrier's
        match, and keeping it left the survey panel naming a carrier the deck is no longer
        about.
        """
        from studio.dataset.source import dataset_in_use

        selected = {i["col"]: v for i, v in zip(ids or [], values or []) if v not in BLANK}
        ticket = supersede.begin(selected)
        state = survey_panel_state(selected, basis, pinned, dataset_in_use(dataset_store),
                                   keep_pin="carrier" not in changed_ids())
        if supersede.stale(ticket, "survey panel"):
            raise PreventUpdate
        return state

    # Peers are their own callback so the SURVEY CARRIER above can drive them: a component
    # cannot be both an Input and an Output of one callback, and the peer group is a
    # function of the carrier — change who the subject is and the group has to follow.
    @app.callback(
        Output("studio-survey-peer-wrap", "children"),
        Output("studio-survey-peer-msg", "children"),
        Input("studio-survey-carrier", "value"),
        Input({"type": "studio-filter", "col": ALL}, "value"),
        Input("studio-data-basis", "value"),
        State({"type": "studio-filter", "col": ALL}, "id"),
        State({"type": "studio-survey-peer", "country": ALL}, "value"),
        State({"type": "studio-survey-peer", "country": ALL}, "id"),
        State("qs-dataset", "data"),
        running=_busy(A.BUSY_FORM),
    )
    def refresh_survey_peers(survey_carrier, values, basis, ids, peer_vals, peer_ids,
                             dataset_store):
        """Read each market's survey peer group off the Peers table, keyed on the carrier.

        A selection made for the previous carrier is discarded for the same reason the
        carrier's own pin is: a peer group belongs to the carrier it was chosen for.
        """
        from studio.dataset.source import dataset_in_use

        selected = {i["col"]: v for i, v in zip(ids or [], values or []) if v not in BLANK}
        ticket = supersede.begin(selected)
        changed = changed_ids()
        groups, note = survey_peer_state(
            selected, basis, survey_carrier, peers_by_country(peer_ids, peer_vals),
            dataset_in_use(dataset_store),
            keep_choice=not ({"carrier", "studio-survey-carrier"} & changed))
        if supersede.stale(ticket, "survey peer group"):
            raise PreventUpdate
        return A.survey_peer_picker(groups), note

    @app.callback(
        Output("studio-scope-preview", "children"),
        Input({"type": "studio-filter", "col": ALL}, "value"),
        Input("studio-period-basis", "value"),
        Input("studio-period-dates", "data"),
        Input("qs-carrier-names", "data"),
        State({"type": "studio-filter", "col": ALL}, "id"),
        State("qs-dataset", "data"),
        running=_busy(A.BUSY_PREVIEW),
    )
    def scope_preview(values, basis, dates, carrier_memory, ids, dataset_store):
        """The live headline figures — the one panel that genuinely queries on each change."""
        from studio.dataset.source import dataset_in_use

        selected = {i["col"]: v for i, v in zip(ids or [], values or []) if v not in BLANK}
        ticket = supersede.begin(selected)
        body = scope_preview_body(
            selected,
            dataset_in_use(dataset_store),
            period_selection(basis, *date_keys(dates)),
            excluded=E.remembered_exclusions(selected.get("carrier"), carrier_memory),
        )
        if supersede.stale(ticket, "scope preview"):
            raise PreventUpdate
        return body

    # ── "What's in your QBR": the pages the deck carries ─────────────────────
    #
    # TWO callbacks, deliberately, and they do not form a cycle:
    #
    #   ticks  ->  the store          (``remember_pages``)
    #   store  ->  the panel          (``deck_pages``)
    #
    # Rebuilding the panel re-creates the checkboxes, which fires ``remember_pages``
    # again — with the same answer. It returns ``no_update`` when nothing changed, so
    # the round trip stops there instead of repainting for ever.

    @app.callback(
        Output("qs-slides", "data"),
        Input({"type": "qs-slide", "axis": ALL, "idx": ALL}, "value"),
        State({"type": "qs-slide", "axis": ALL, "idx": ALL}, "id"),
        State("qs-slides", "data"),
        prevent_initial_call=True,
    )
    def remember_pages(values, ids, stored):
        """Write the ticked pages to the store the deck is built from."""
        if not ids:
            return no_update
        chosen = slides_from_form(ids, values)
        if chosen == DeckSlides.from_store(stored):
            return no_update
        return chosen.as_store()

    @app.callback(
        Output("studio-template-sections", "children"),
        Input("qs-slides", "data"),
        Input("studio-data-basis", "value"),
        Input("studio-deliverable", "value"),
        # Same full-page cue as the other Setup controls: any input re-derives the
        # page list, and the author should see that it is happening.
        running=_busy(A.BUSY_SECTIONS),
        prevent_initial_call=True,
    )
    def deck_pages(stored, basis, report=None):
        """Repaint the page list: what is ticked, and what the deck now costs.

        Two inputs because two choices change the deck. The ticks decide which pages (and
        so which sub-decks) are built; the DATA BASIS decides whether each country block is
        followed by a Carrier Survey page, which is sourced from a different book entirely.
        """
        if DV.is_exec_summary(report):
            # The executive summary's pages are fixed: listed, nothing to tick.
            return DV.exec_summary_pages_panel()
        return A.template_sections_panel(basis=basis, slides=DeckSlides.from_store(stored))
