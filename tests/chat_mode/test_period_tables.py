"""QoQ, MoM, TTM, YTD and YoY over the past N years, as tables.

The book is simple enough to check by hand: CHUBB writes $10M a month in 2023, $12M in
2024 and $15M in 2025, except that December is always double. The data stops in November
2025, so the last quarter and the last year are both unfinished.
"""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from core.chat_mode.clock import resolve_period
from core.chat_mode.contracts import DataCoverage, Understanding
from core.chat_mode.period_views import read_views, timeframe_only
from tests.chat_mode.book import Conversation, name
from ui.components.chat_mode import plain_answer

CHUBB = name("carrier", "chubb")
MONTHLY = {2023: 10, 2024: 12, 2025: 15}


@pytest.fixture()
def chat():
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
        for carrier, size in (("CHUBB", 1.0), ("AIG", 2.0)):
            for product, share in (("Property", 0.75), ("Cyber", 0.25)):
                for year, millions in MONTHLY.items():
                    for month in range(1, 12 if year == 2025 else 13):
                        value = millions * size * share * (2 if month == 12 else 1)
                        conn.execute(
                            text(
                                "INSERT INTO GPR VALUES (:c, 'Japan', :p, :y, :v, :d)"
                            ),
                            {
                                "c": carrier,
                                "p": product,
                                "y": year,
                                "v": value * 1e6,
                                "d": f"{year}-{month:02d}-15",
                            },
                        )
    return Conversation(engine)


def only_table(result):
    (table,) = result.body.tables
    return table


def rows_of(table, column: str) -> dict[str, dict[str, str]]:
    return {row[column]: dict(row) for row in table.rows}


# ── Each view ───────────────────────────────────────────────────────────────


def test_quarter_on_quarter(chat):
    result = chat.ask(
        "QoQ premium for chubb for the past 2 years", CHUBB, time_phrase="past 2 years"
    )
    rows = rows_of(only_table(result), "Quarter")
    assert list(rows)[0] == "Q4 2025 (Oct–Nov)" and list(rows)[-1] == "Q1 2024"
    assert len(rows) == 8
    assert rows["Q3 2025"] == {
        "Quarter": "Q3 2025",
        "Premium": "$45.0M",
        "QoQ change": "$0",
        "QoQ %": "0.0%",
        "YoY %": "+25.0%",
    }
    assert rows["Q1 2025"]["QoQ %"] == "-6.2%"  # 45 after 12 + 12 + 24
    assert rows["Q1 2024"]["QoQ %"] == "-10.0%"  # 36 after 40, from the year before


def test_an_unfinished_quarter_is_not_compared_with_a_finished_one(chat):
    result = chat.ask("QoQ premium for chubb past 2 years", CHUBB)
    latest = only_table(result).rows[0]
    assert latest["QoQ %"] == "—"
    assert latest["YoY %"] == "+25.0%"  # Oct-Nov against Oct-Nov
    assert "not finished" in result.text


def test_month_on_month(chat):
    table = only_table(chat.ask("MoM for chubb past 2 years", CHUBB))
    rows = rows_of(table, "Month")
    assert len(rows) == 23
    assert rows["Dec 2024"]["Premium"] == "$24.0M"
    assert rows["Dec 2024"]["MoM %"] == "+100.0%"
    assert rows["Jan 2025"]["MoM %"] == "-37.5%"


def test_trailing_twelve_months(chat):
    table = only_table(chat.ask("TTM analysis for chubb past 2 years", CHUBB))
    rows = rows_of(table, "12 months to")
    # Dec 2024 (24) + 11 x 15 = 189, against Dec 2023 (20) + 11 x 12 = 152.
    assert rows["Nov 2025"]["Premium"] == "$189.0M"
    assert rows["Nov 2025"]["YoY %"] == "+24.3%"


def test_year_to_date_cuts_every_year_at_the_same_month(chat):
    table = only_table(
        chat.ask("ytd analysis for chubb past 3 years", CHUBB, time_phrase="ytd")
    )
    rows = rows_of(table, "Year to date")
    assert [r["Premium"] for r in rows.values()] == ["$165.0M", "$132.0M", "$110.0M"]
    assert rows["Jan–Nov 2025"]["YoY %"] == "+25.0%"


def test_premium_over_years_is_a_yearly_table_and_like_for_like(chat):
    table = only_table(chat.ask("premium for chubb for the past three years", CHUBB))
    rows = rows_of(table, "Year")
    assert rows["2025 (Jan–Nov)"]["YoY %"] == "+25.0%"
    assert rows["2024"]["Premium"] == "$156.0M"


# ── Several at once, spans, follow-ups ──────────────────────────────────────


def test_all_of_them_in_one_question_give_one_table_each(chat):
    result = chat.ask(
        "quarter on quarter or MoM, or ttm or ytd analysis for chubb past 2 years",
        CHUBB,
        time_phrase="past 2 years",
    )
    assert [t.title for t in result.body.tables] == [
        "Quarter on quarter",
        "Month on month",
        "Trailing 12 months",
        "Year to date",
    ]
    assert not chat.planner_was_called


@pytest.mark.parametrize(
    ("span", "quarters"),
    [("past 1 year", 4), ("past 2 years", 8), ("last three years", 12)],
)
def test_any_number_of_years(chat, span, quarters):
    result = chat.ask(f"QoQ for chubb {span}", CHUBB, time_phrase=span)
    assert len(only_table(result).rows) == quarters


def test_more_years_than_the_data_holds_is_said(chat):
    result = chat.ask("QoQ for chubb past 5 years", CHUBB, time_phrase="past 5 years")
    assert len(only_table(result).rows) == 12
    assert any("3 of the 5 years" in n for n in result.transparency.notes)


def test_the_last_n_quarters(chat):
    result = chat.ask(
        "QoQ for chubb, last 6 quarters", CHUBB, time_phrase="last 6 quarters"
    )
    assert only_table(result).rows[-1]["Quarter"] == "Q3 2024"
    assert len(only_table(result).rows) == 6


def test_no_timeframe_means_two_years_and_is_not_asked_about(chat):
    result = chat.ask(
        "quarter on quarter for chubb", CHUBB, time_phrase="quarter on quarter"
    )
    assert result.status == "answered"
    assert len(only_table(result).rows) == 8


def test_follow_ups_switch_the_view_or_the_carrier(chat):
    chat.ask("QoQ for chubb past 3 years", CHUBB, time_phrase="past 3 years")
    monthly = chat.ask(
        "now month on month", time_phrase="month on month", is_follow_up=True
    )
    assert only_table(monthly).title == "Month on month"
    assert len(only_table(monthly).rows) == 35
    other = chat.ask("what about AIG?", name("carrier", "AIG"), is_follow_up=True)
    assert only_table(other).title == "Month on month"
    assert only_table(other).rows[0]["Premium"] == "$30.0M"


def test_by_product_gives_each_product_its_rows(chat):
    result = chat.ask("QoQ for chubb by product past 2 years", CHUBB)
    table = only_table(result)
    assert table.columns[:2] == ("Product", "Quarter")
    assert len(table.rows) == 16 and table.rows[0]["Product"] == "Property"


def test_two_carriers_get_their_own_rows(chat):
    result = chat.ask("QoQ chubb and AIG 2025", CHUBB, name("carrier", "AIG"))
    assert {r["Carrier"] for r in only_table(result).rows} == {"CHUBB", "AIG"}


# ── What is left to the other calculations ──────────────────────────────────


@pytest.mark.parametrize(
    ("question", "views"),
    [
        ("QoQ for Chubb", ("qoq",)),
        ("monthly premium trend", ("mom",)),
        ("rolling 12 months premium for Chubb", ("ttm",)),
        ("YTD premium for Chubb", ()),  # one figure, as before
        ("YoY growth for Chubb", ()),
        ("YoY for the past 4 years", ("yoy",)),
        ("QoQ share of wallet", ()),
        ("top 5 products by quarter", ()),
        ("premium by product for the past 2 years", ()),
        ("premium for Chubb", ()),
    ],
)
def test_which_questions_get_a_period_table(question, views):
    assert read_views(Understanding(question), question) == views


@pytest.mark.parametrize(
    ("phrase", "left"),
    [
        ("quarter on quarter", ""),
        ("on a quarterly basis", ""),
        ("QoQ for past 2 years", "for past 2 years"),
        ("ytd", "ytd"),
        ("last 3 years", "last 3 years"),
    ],
)
def test_a_view_is_not_a_timeframe(phrase, left):
    assert timeframe_only(phrase) == left


def test_a_carrier_that_starts_mid_year_keeps_its_first_year(chat):
    """Its first months are zero, not missing: 2024 must stay in the YTD table."""
    with chat.engine.begin() as conn:
        for day, value in (("2024-03-15", 6e6), ("2025-02-15", 9e6)):
            conn.execute(
                text("INSERT INTO GPR VALUES ('QBE','Japan','Cyber',:y,:v,:d)"),
                {"y": int(day[:4]), "v": value, "d": day},
            )
    table = only_table(
        chat.ask("ytd analysis for QBE past 3 years", name("carrier", "QBE"))
    )
    assert [(r["Premium"], r["YoY %"]) for r in table.rows] == [
        ("$9.0M", "+50.0%"),
        ("$6.0M", "—"),
    ]


def test_a_measure_the_data_lacks_is_not_answered_with_premium(chat):
    both = chat.ask("QoQ premium and loss ratio for chubb past 2 years", CHUBB)
    assert only_table(both).rows and "couldn't answer loss ratio" in both.text
    alone = chat.ask("QoQ loss ratio for chubb", CHUBB)
    assert not alone.body.tables and "loss ratio" in alone.text


def test_past_n_years_counts_back_from_the_data_not_from_today():
    coverage = DataCoverage(latest_year=2025, grain="month", latest_position=12)
    period = resolve_period("past 2 years", date(2026, 12, 14), coverage)
    assert period.years == (2024, 2025)
    assert resolve_period(
        "last couple of years", date(2026, 12, 14), coverage
    ).years == (
        2024,
        2025,
    )


def test_the_card_draws_every_table(chat):
    from dataclasses import asdict

    result = chat.ask("QoQ and MoM for chubb past 2 years", CHUBB)
    card = str(plain_answer({"content": result.text, "chat_body": asdict(result.body)}))
    assert card.count("chat-table-title") == 2
