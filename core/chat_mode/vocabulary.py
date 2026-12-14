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
    "client": "Client",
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


def kind_of_column(flow: str, column: str) -> str:
    """The kind of name a column holds, or "" when Chat mode does not filter by it."""
    for kind, columns in KIND_COLUMNS.get(flow, {}).items():
        if column in columns:
            return kind
    return ""


#: Measures people ask for that the dataset has no figure for, and how they say it.
UNAVAILABLE_MEASURES: dict[str, dict[str, str]] = {
    "gpr": {
        "loss ratio": r"\bloss(?:es)? ratios?\b",
        "combined ratio": r"\bcombined ratios?\b",
        "claims": r"\bclaims?\b",
        "commission": r"\b(?:commissions?|brokerage)\b",
        "profitability": r"\b(?:profits?|profitability|margins?)\b",
        "retention rate": r"\bretention\b",
        "a forecast": r"\b(?:forecasts?|projections?|predict\w*)\b",
        "a budget or target": r"\bbudgets?\b|\b(?:vs\.?|versus|against|our|the|to) targets?\b",
    },
    "survey": {  # run once a year
        "quarterly or monthly survey figures": (
            r"\bq\W?o\W?q\b|\bm\W?o\W?m\b|\bttm\b|\b(?:quarterly|monthly)\b"
            r"|\bquarter (?:on|over) quarter\b|\bmonth (?:on|over) month\b"
        ),
    },
}

#: What each calculation gives, in the words an answer would use.
TOOL_LABELS: dict[str, str] = {
    "compute_breakdown": "the figure",
    "compute_rank": "rank",
    "compute_yoy": "growth",
    "compute_yoy_to_date": "growth",
    "compute_period_change": "period change",
    "compute_period_series": "the trend over time",
    "compute_aligned_periods": "the like-for-like change",
    "compute_contribution": "what drove the change",
    "compute_ttm": "the trailing 12 months",
    "compute_share_of_wallet": "share of wallet",
    "compute_share_of_portfolio": "share of portfolio",
    "compute_peer_average_total": "the peer average",
    "compute_peer_average": "the peer average",
    "compute_market_presence": "market presence",
    "find_whitespace": "whitespace",
    "find_service_gaps": "service gaps",
    "compute_nps": "NPS",
    "compute_attribute_breakdown": "scores by attribute",
}
