"""Which legal entities of the subject carrier group a run's premium counts.

Setup picks a carrier GROUP (``Carrier_Group``) and then, below it, the carrier NAMES
(``Carrier_Name``) — the entities the group writes through. Every entity starts ticked; the
author can untick any of them for the final deck.

The two answer different questions, and the split is deliberate:

  * the GROUP is who the deck is about — its name on every slide, and its peer set (the
    Peers table keys on the group);
  * the NAMES are which premium counts — an unticked entity's rows leave the run's working
    book (:mod:`studio.book`), so every premium figure, share, rank and movement is computed
    over the entities that stayed.

Exclusions rather than inclusions, for the same reason ``DeckSlides`` stores exclusions: an
entity that appears in the book later (a new market added to the run) joins the deck instead
of being silently left out of a saved selection.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

CARRIER_GROUP_COLUMN = "Carrier_Group"
CARRIER_NAME_COLUMN = "Carrier_Name"

# The selection key the exclusions ride in (``start_generate`` → ``book_spec``).
SELECTION_KEY = "excluded_carrier_names"

NO_ENTITY_MESSAGE = (
    "Select at least one carrier name — the deck needs some premium to report."
)


@dataclass(frozen=True)
class EntityScope:
    """The entities of ``carrier`` a run leaves out. Part of a working book's cache key."""

    carrier: str
    excluded: tuple[str, ...]

    def describe(self) -> str:
        return f"{self.carrier} without {', '.join(self.excluded)}"


@dataclass(frozen=True)
class PickerState:
    """What the Carrier Name picker shows, and the memory it keeps between filter changes."""

    options: list[dict[str, str]]
    value: list[str]
    disabled: bool
    placeholder: str
    memory: dict[str, Any]


def entity_scope(selection: Mapping[str, Any] | None) -> EntityScope | None:
    """The scope a Setup selection asks for — ``None`` when every entity counts."""
    selection = selection or {}
    carrier = (selection.get("filters") or {}).get("carrier")
    excluded = _clean_names(selection.get(SELECTION_KEY))
    if not carrier or isinstance(carrier, (list, tuple, set)) or not excluded:
        return None
    return EntityScope(carrier=str(carrier), excluded=excluded)


def excluded_names(
    offered: Iterable[Any], chosen: Iterable[Any] | None
) -> tuple[str, ...]:
    """The offered names the author unticked, sorted so equal answers key equally."""
    kept = set(_clean_names(chosen))
    return tuple(name for name in _clean_names(offered) if name not in kept)


def kept_names(names: Sequence[str], excluded: Iterable[str]) -> list[str]:
    """``names`` minus the exclusions, in the order offered."""
    dropped = set(excluded)
    return [name for name in names if name not in dropped]


def picker_state(
    carrier: Any,
    options: list[dict[str, str]],
    memory: Mapping[str, Any] | None,
) -> PickerState:
    """The picker for ``carrier`` given the entities on offer and what was unticked before.

    The memory is ``{"carrier": …, "excluded": […]}``. Exclusions belong to the carrier they
    were made for: pick another carrier and every one of ITS entities starts ticked. An
    exclusion the current filters do not offer is kept, not forgotten — narrowing to one
    product and back must not tick an entity the author left out.
    """
    if not carrier:
        return PickerState([], [], True, "Pick a carrier first", {})
    excluded = list(remembered_exclusions(carrier, memory))
    memory_out = {"carrier": carrier, "excluded": excluded}
    if not options:
        return PickerState([], [], True, "No carrier names in this book", memory_out)
    names = [str(option["value"]) for option in options]
    return PickerState(
        options=options,
        value=kept_names(names, excluded),
        disabled=False,
        placeholder="Select carrier names",
        memory=memory_out,
    )


def edited_memory(
    carrier: Any,
    offered: Iterable[Any],
    chosen: Iterable[Any] | None,
    memory: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """The memory after the author ticks or unticks names in the picker.

    What is on offer is decided afresh; exclusions of names NOT on offer are carried over.
    """
    offered_names = set(_clean_names(offered))
    hidden = [
        n for n in remembered_exclusions(carrier, memory) if n not in offered_names
    ]
    excluded = _clean_names([*hidden, *excluded_names(offered_names, chosen)])
    return {"carrier": carrier, "excluded": list(excluded)}


def remembered_exclusions(
    carrier: Any, memory: Mapping[str, Any] | None
) -> tuple[str, ...]:
    """The exclusions ``memory`` holds for ``carrier`` — none when made for another one."""
    memory = memory or {}
    if not carrier or memory.get("carrier") != carrier:
        return ()
    return _clean_names(memory.get("excluded"))


def selection_exclusions(
    carrier: Any, memory: Mapping[str, Any] | None
) -> list[str] | None:
    """What a Generate carries: the exclusions made for THIS carrier, else ``None``."""
    return list(remembered_exclusions(carrier, memory)) or None


def nothing_chosen(options: Sequence[Any] | None, chosen: Sequence[Any] | None) -> bool:
    """Whether the author unticked every entity on offer — a deck with no premium."""
    return bool(options) and not _clean_names(chosen)


def exclusion_sql(scope: EntityScope) -> tuple[str, list[str]]:
    """``(condition, params)`` keeping every row except the scope's unticked entities."""
    marks = ", ".join("?" for _ in scope.excluded)
    condition = (
        f'NOT ("{CARRIER_GROUP_COLUMN}" = ? COLLATE NOCASE '
        f'AND "{CARRIER_NAME_COLUMN}" IN ({marks}))'
    )
    return condition, [scope.carrier, *scope.excluded]


def exclusion_mask(frame: Any, scope: EntityScope) -> Any:
    """The pandas twin of :func:`exclusion_sql` — ``True`` for every row that stays."""
    group = frame[CARRIER_GROUP_COLUMN].astype(str).str.strip().str.lower()
    in_group = group == scope.carrier.strip().lower()
    unticked = frame[CARRIER_NAME_COLUMN].astype(str).isin(set(scope.excluded))
    return ~(in_group & unticked)


def _clean_names(values: Iterable[Any] | Any | None) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, str):
        values = (values,)
    return tuple(sorted({str(v) for v in values if str(v or "").strip()}))
