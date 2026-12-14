"""A premium book and a broker survey that disagree, for the two-dataset questions.

Carriers are spelled differently in each ("CHUBB" / "Chubb"), and so is one product
("Financial Lines" / "FINPRO"), as they are in the real warehouse.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

#: product: premium in millions for 2024 and 2025.
PREMIUM = {
    "Property": (80, 100),
    "Financial Lines": (40, 44),
    "Cyber": (30, 24),
    "Marine": (20, 18),
}
#: practice: (Chubb's score, its peer's) for 2023, 2024 and 2025.
SCORES = {
    "Property": ((8.0, 7.5), (8.2, 7.6), (8.8, 7.9)),
    "FINPRO": ((7.0, 7.4), (7.2, 7.3), (7.4, 7.2)),
    "Cyber": ((6.0, 7.0), (5.9, 7.0), (5.2, 7.0)),
    "Claims": ((6.5, 6.4), (6.6, 6.4), (6.7, 6.4)),
}
#: Added to a practice's score, so the two survey areas differ.
AREAS = {"Underwriting": 0.5, "Claims handling": -0.5}


def make_survey_book(surveyed: bool = True) -> Any:
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE GPR (Carrier_Group TEXT, Country TEXT, Product_Line TEXT, "
                "Year INTEGER, Premium REAL, Billing_Date TEXT)"
            )
        )
        for carrier, share in (("CHUBB", 1.0), ("AIG", 0.5)):
            for product, by_year in PREMIUM.items():
                for year, millions in zip((2024, 2025), by_year, strict=True):
                    conn.execute(
                        text("INSERT INTO GPR VALUES (:c, 'Japan', :p, :y, :v, :d)"),
                        {
                            "c": carrier,
                            "p": product,
                            "y": year,
                            "v": millions * share * 1e6,
                            "d": f"{year}-12-15",
                        },
                    )
        add_survey(conn, "Japan", SCORES if surveyed else {})
    return engine


def add_survey(conn: Any, country: str, scores: dict[str, Any]) -> None:
    conn.execute(
        text(
            "CREATE TABLE Carriers (SurveyCountry TEXT, Carrier TEXT, "
            "SurveyPractice TEXT, Sections TEXT, Survey_Year INTEGER, Score REAL, "
            '"NPS Score" REAL)'
        )
    )
    conn.execute(text("DROP TABLE IF EXISTS Peers"))
    conn.execute(
        text(
            "CREATE TABLE Peers (Carrier_Group TEXT, Overall_Peer_Group TEXT, "
            "Carrier TEXT, Peers TEXT, Country TEXT)"
        )
    )
    conn.execute(
        text("INSERT INTO Peers VALUES ('CHUBB', 'AIG', 'Chubb', 'AIG', :m)"),
        {"m": country},
    )
    for practice, by_year in scores.items():
        for year, pair in zip((2023, 2024, 2025), by_year, strict=True):
            for carrier, score in zip(("Chubb", "AIG"), pair, strict=True):
                for area, tilt in AREAS.items():
                    conn.execute(
                        text(
                            "INSERT INTO Carriers VALUES (:m, :c, :p, :a, :y, :s, :n)"
                        ),
                        {
                            "m": country,
                            "c": carrier,
                            "p": practice,
                            "a": area,
                            "y": year,
                            "s": score + tilt,
                            "n": score - 1,
                        },
                    )
