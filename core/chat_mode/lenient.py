"""Types that accept a model's near-miss instead of failing the whole question.

The schema the model is shown stays strict: the allowed kinds, plain strings, lists. But
when one label is off ("account" as a kind of name) or one field comes back empty, the
rest of the reading is still good, and an error there cost the user their answer. Each
type here turns the near-miss into the nearest safe value.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator

#: A name of a kind the model could not place. Like "client" (client names are
#: confidential: ranked lists only, never a filter) it matches no column, so the answer
#: says it was not applied rather than silently dropping it.
OTHER = "other"

_KINDS = (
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
)
_KIND_SYNONYMS = {
    "account": "client",
    "customer": "client",
    "insured": "client",
    "policyholder": "client",
    "insurer": "carrier",
    "market": "country",
    "sector": "industry",
    "line": "product",
    "line_of_business": "product",
    "product_line": "product",
    "client_segment": "segment",
}


def read_kind(value: Any) -> str:
    kind = str(value or "").strip().lower().replace(" ", "_")
    for spelling in (kind, kind.removesuffix("s"), re.sub("ies$", "y", kind)):
        spelling = _KIND_SYNONYMS.get(spelling, spelling)
        if spelling in _KINDS:
            return spelling
    return OTHER


def read_text(value: Any) -> str:
    return "" if value is None else str(value)


def read_flag(value: Any) -> Any:
    return False if value is None else value


def read_list(value: Any) -> Any:
    if value is None or value == "":
        return []
    return [value] if isinstance(value, str) else value


def read_mentions(value: Any) -> list[Any]:
    """A bare "Chubb" instead of {kind, text} keeps its text, with no kind."""
    if isinstance(value, dict):
        value = [value]
    return [
        {"kind": OTHER, "text": item} if isinstance(item, str) else item
        for item in read_list(value)
        if item
    ]


def read_message_kind(value: Any) -> str:
    known = {"greeting", "help", "set_preference", "clear_preferences", "off_topic"}
    return value if value in known else "data_question"


def read_flow(value: Any) -> str:
    return "survey" if str(value or "").strip().lower() == "survey" else "gpr"


NameKind = Annotated[
    Literal[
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
        "other",
    ],
    BeforeValidator(read_kind),
]
MessageKind = Annotated[
    Literal[
        "data_question",
        "greeting",
        "help",
        "set_preference",
        "clear_preferences",
        "off_topic",
    ],
    BeforeValidator(read_message_kind),
]
Flow = Annotated[Literal["gpr", "survey"], BeforeValidator(read_flow)]
Text = Annotated[str, BeforeValidator(read_text)]
Flag = Annotated[bool, BeforeValidator(read_flag)]
TextList = Annotated[list[Text], BeforeValidator(read_list)]

# ── Words that describe what to list, not a name ────────────────────────────

_DESCRIBES = frozenset(
    """a account accounts all and any best biggest broker brokers business by carrier
    carriers client clients cover countries country customer customers each every
    highest industries industry insured insureds insurer insurers key largest leading
    line lines main market markets name names of peer peers policyholder policyholders
    product products region regions sector sectors segment segments the their its top""".split()
)


def is_a_name(text: str) -> bool:
    """False for "accounts" or "top 5 clients": what to list, not which one."""
    words = re.findall(r"[a-z]+", text.lower())
    return any(word not in _DESCRIBES for word in words)
