"""The business words Chat mode speaks: which column each kind of name lives in.

One table per flow, so adding a kind of filter is a line here and nothing else.
"""

from __future__ import annotations

#: kind of name -> the columns it can match, most likely first.
KIND_COLUMNS: dict[str, dict[str, tuple[str, ...]]] = {
    "gpr": {
        "carrier": ("Carrier_Group",),
        "country": ("Country",),
        "region": ("Region",),
        "product": ("Product_Line", "Business_Line", "Cover_Line"),
        "segment": ("Client_Segment",),
        "industry": ("SIC_Major_Class", "SIC_Minor_Class"),
    },
    "survey": {
        "carrier": ("Carrier",),
        "country": ("SurveyCountry",),
        "region": ("Region",),
        "practice": ("SurveyPractice",),
        "product": ("SurveyPractice",),
        "section": ("Sections", "Section"),
        "attribute": ("Attributes", "Attribute"),
        "segment": ("SurveySegment",),
    },
}

KIND_LABELS: dict[str, str] = {
    "carrier": "Carrier",
    "country": "Country",
    "region": "Region",
    "product": "Product",
    "segment": "Segment",
    "industry": "Industry",
    "practice": "Practice",
    "section": "Section",
    "attribute": "Attribute",
}

#: The kinds that count as "scope" — a question naming none of these, and no
#: timeframe, is asked which market it means.
SCOPE_KINDS = frozenset({"carrier", "country", "region"})

FLOW_LABELS: dict[str, str] = {"gpr": "Premium", "survey": "Survey"}

#: Headers for the table, by stored column name.
COLUMN_LABELS: dict[str, str] = {
    "Carrier_Group": "Carrier",
    "Carrier": "Carrier",
    "Country": "Country",
    "SurveyCountry": "Country",
    "Region": "Region",
    "Product_Line": "Product",
    "Business_Line": "Business line",
    "Cover_Line": "Cover line",
    "Client_Segment": "Segment",
    "CLIENT_NAME": "Client",
    "SIC_Major_Class": "Industry",
    "SIC_Minor_Class": "Industry (detail)",
    "SurveyPractice": "Practice",
    "Year": "Year",
    "Survey_Year": "Year",
    "year": "Year",
    "entity": "Name",
}

#: Names that are never a carrier filter: Marsh is the broker whose book this is.
NOT_A_CARRIER = frozenset({"marsh", "marsh mclennan", "mmc"})


def columns_for(flow: str, kind: str) -> tuple[str, ...]:
    return KIND_COLUMNS.get(flow, {}).get(kind, ())


def kind_label(kind: str) -> str:
    return KIND_LABELS.get(kind, kind.replace("_", " ").title())


def column_label(column: str) -> str:
    return COLUMN_LABELS.get(column, column.replace("_", " ").strip())
