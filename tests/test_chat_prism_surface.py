"""The Prism conversation surface: what an answer states, and where it states it.

Every check here is one of the reported UX defects, pinned so it cannot come
back:

  * the greeting filled the first screen, so the composer — the only thing on
    that screen you can act on — was the last thing you reached;
  * the analytical tools sat behind an unlabelled "+", and the peer set the
    benchmarks were computed against was never stated at all;
  * a chart scrolled away the moment you asked about it;
  * an answer buried its conclusion inside a paragraph, and buried the dataset
    it came from inside a closed drawer;
  * four equal-weight buttons under every answer said nothing about which one
    the answer was for;
  * under the desktop breakpoint the rail stayed a column and the content ran
    off the left edge.

Structural facts, so they are checked against the rendered tree and the
stylesheets rather than by eye.

Run:  pytest tests/test_chat_prism_surface.py -q -o pythonpath=.
"""
from __future__ import annotations

import re
from pathlib import Path

from dash.development.base_component import Component

from ui.analysis import dock_target
from ui.components.analysis_dock import DOCK_NS, dock_body
from ui.components.answer_actions import (
    ACTIONS,
    MAX_FOLLOWUPS,
    AnswerContext,
    actions_for,
    answer_footer,
    next_questions,
    promoted_action,
)
from ui.components.answer_lead import key_figures, split_lead
from ui.components.chatbot import (
    ai_message,
    chatbot_page,
    custom_peers_cue,
    user_message,
    welcome_hero,
)
from ui.components.provenance import dataset_label, provenance_drawer
from ui.components.turn import format_stamp

CHAT_CSS = Path("assets/va_shell_chat.css").read_text(encoding="utf-8")
V2_CSS = __import__("pathlib").Path("assets/va_shell_chat_v2.css").read_text(encoding="utf-8")
SHELL_CSS = Path("assets/va_shell.css").read_text(encoding="utf-8")

CONTRIBUTION = {
    "measure": "premium",
    "dimension": "product_line",
    "prior_period": "Q2 2025",
    "current_period": "Q2 2026",
    "prior_total": 100_000_000.0,
    "current_total": 112_000_000.0,
    "total_move": 12_000_000.0,
    "drivers": [
        {"name": "Property", "prior": 50e6, "current": 56e6, "delta": 6e6},
        {"name": "Casualty", "prior": 34e6, "current": 38e6, "delta": 4e6},
        {"name": "Specialty", "prior": 16e6, "current": 18e6, "delta": 2e6},
    ],
}

PROVENANCE = {
    "state": "verified",
    "question": "What drove premium growth in Q2?",
    "queries": [
        {
            "table": "fact_premium",
            "sql": "SELECT product_line, SUM(premium) FROM fact_premium GROUP BY 1",
            "rows": [{"product_line": "Property", "premium": 56}],
        }
    ],
}

SCOPE = [
    {"key": "carrier", "label": "Carrier", "value": "Zurich",
     "icon": "bi bi-building", "source": "asked in this question"},
    {"key": "year", "label": "Period", "value": "Q2 2026",
     "icon": "bi bi-calendar3", "source": "asked in this question"},
]


# ── helpers ──────────────────────────────────────────────────────────────────


def walk(node):
    if isinstance(node, Component):
        yield node
        for child in node._traverse():
            if isinstance(child, Component):
                yield child
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from walk(item)


def ids(node) -> set:
    return {n.id for n in walk(node) if isinstance(getattr(n, "id", None), str)}


def classes(node) -> list:
    return [(getattr(n, "className", "") or "") for n in walk(node)]


def texts(node, class_name: str) -> list:
    return [
        n.children
        for n in walk(node)
        if (getattr(n, "className", "") or "") == class_name
    ]


def rule_for(css: str, selector: str) -> str:
    blocks = re.findall(r"(?m)^" + re.escape(selector) + r"\s*\{([^}]*)\}", css)
    assert blocks, f"no rule found for {selector}"
    return blocks[-1]


# ── the finding, pulled to the front ─────────────────────────────────────────


def test_the_conclusion_is_set_as_the_conclusion():
    lead = split_lead("Premium grew 12%. Property led the increase.\n\nThe rest.")
    assert lead.headline == "Premium grew 12%."
    assert lead.standfirst == "Property led the increase."
    assert lead.body == "The rest."


def test_promoting_the_lead_never_loses_a_word():
    """Typography, not summarisation: the three parts put the answer back."""
    source = "Premium grew 12%. Property led it.\n\n### Detail\n- one\n- two"
    lead = split_lead(source)
    rebuilt = f"{lead.headline} {lead.standfirst}\n\n{lead.body}"
    assert rebuilt == source


def test_a_structured_answer_keeps_the_structure_its_writer_chose():
    for source in (
        "### Executive summary\nPremium grew.",
        "- Premium grew 12%\n- Property led",
        "| a | b |\n| - | - |",
    ):
        assert split_lead(source) .headline == ""
        assert split_lead(source).body == source


def test_a_paragraph_wearing_a_full_stop_is_not_a_headline():
    """Past ~190 characters, setting the first sentence large hurts the read."""
    long_first = "Premium " + "grew and grew " * 20 + "in Q2. Then it stopped."
    assert split_lead(long_first).headline == ""


def test_a_decimal_point_does_not_end_a_sentence():
    lead = split_lead("Premium reached $112.4M in Q2. Property led it.")
    assert lead.headline == "Premium reached $112.4M in Q2."


def test_the_key_figures_come_from_the_same_totals_as_the_bars():
    figures = key_figures(CONTRIBUTION)
    assert [f.value for f in figures] == ["$112.0M", "+12%"]
    assert figures[0].label == "Premium (Q2 2026)"
    assert figures[1].label == "Change vs Q2 2025"


def test_an_answer_with_no_decomposition_invents_no_figures():
    assert key_figures(None) == []
    assert key_figures({"drivers": [], "note": "nothing to decompose"}) == []


# ── what the answer states about itself ──────────────────────────────────────


def test_an_answer_names_who_wrote_it_and_when():
    message = ai_message(
        "Premium grew 12%. Property led it.", True, idx=1,
        shape="analyst", ts="2026-09-09T16:14:00", source="Premium",
    )
    assert texts(message, "turn-name") == ["Virtual Analyst"]
    assert texts(message, "turn-stamp") == ["9 Sep 2026, 4:14 PM"]


def test_a_transcript_saved_before_stamping_renders_without_a_time():
    """An unstamped answer must not be labelled with the time it was reopened."""
    message = ai_message("Premium grew.", False, idx=1)
    assert texts(message, "turn-stamp") == []
    assert format_stamp("") == ""


def test_the_dataset_is_readable_without_opening_the_drawer():
    drawer = provenance_drawer(PROVENANCE, period="Q2 2026")
    chip = texts(drawer, "prov-dataset")
    assert chip and "Q2 2026" in chip[0][1].children
    assert texts(drawer, "prov-summary-text") == ["Source & calculation"]


def test_the_dataset_chip_is_named_in_business_words_not_schema_ones():
    assert "fact_" not in dataset_label(PROVENANCE)
    assert dataset_label(PROVENANCE, "Q2 2026").endswith("Q2 2026")


def test_the_answer_states_the_period_it_ran_under_in_its_scope():
    """The period is stated on the answer's own scope pills.

    It used to ride on the source line of the calculation drawer, which is no
    longer drawn; the pills are what every answer carries.
    """
    message = ai_message(
        "Premium grew 12%. Property led it.", True, idx=1, shape="analyst",
        scope=SCOPE, provenance=PROVENANCE,
    )
    rendered = " ".join(str(getattr(n, "children", "")) for n in walk(message))
    assert "Q2 2026" in rendered
    assert not any("prov-dataset" in c for c in classes(message))


# ── one promoted action ──────────────────────────────────────────────────────


def test_exactly_one_action_is_promoted():
    ctx = AnswerContext(idx=1, shape="analyst", has_rows=True)
    footer = answer_footer(ctx, content="x")
    primary = [c for c in classes(footer) if "answer-action-btn is-primary" in c]
    assert len(primary) == 1


def test_the_promoted_action_is_one_this_answer_can_actually_take():
    """Promoting a step the answer cannot run is worse than promoting none."""
    lookup = AnswerContext(idx=0, shape="direct", has_rows=True)
    assert promoted_action(actions_for(lookup)).key == "export"

    bare = AnswerContext(idx=0, shape="direct")
    assert promoted_action(actions_for(bare)) is None
    assert "is-primary" not in " ".join(classes(answer_footer(bare, content="x")))


def test_the_promoted_action_is_drawn_first():
    ctx = AnswerContext(idx=1, shape="analyst", has_rows=True)
    keys = [
        c["action"]
        for c in (getattr(n, "id", None) for n in walk(answer_footer(ctx, content="x")))
        if isinstance(c, dict) and c.get("type") == "answer-action"
    ]
    assert keys[0] == "decision"
    assert set(keys) == {a.key for a in ACTIONS}


# ── where next: one list, not two features ───────────────────────────────────


FOLLOWUPS = [
    "What drove the Property growth?",
    "How does AXA compare with Allianz?",
    "Show the whitespace in Cyber",
    "And by industry?",
]


def answer_with_followups(questions=FOLLOWUPS):
    return ai_message(
        "Premium grew 12%. Property led it.", True, idx=1, shape="analyst",
        followups=questions,
    )


def next_chips(node):
    return [
        n for n in walk(node)
        if "answer-next-chip" in (getattr(n, "className", "") or "")
    ]


def test_every_followup_is_offered_in_one_place():
    """The defect: the first rode on the card and the rest were a separate block
    under it — one idea, two labels, two alignments, two chip vocabularies."""
    chips = next_chips(answer_with_followups())
    assert [c.id["q"] for c in chips] == FOLLOWUPS[:MAX_FOLLOWUPS]


def test_the_list_stops_before_it_becomes_a_menu():
    assert MAX_FOLLOWUPS == 3
    assert len(next_chips(answer_with_followups())) == MAX_FOLLOWUPS


def test_the_first_one_leads_the_list_it_belongs_to():
    """Promoted by fill, not by being somewhere else."""
    lead, *rest = next_chips(answer_with_followups())
    assert "is-lead" in lead.className
    assert all("is-lead" not in c.className for c in rest)


def test_they_all_sit_in_the_same_row():
    row = [n for n in walk(answer_with_followups())
           if (getattr(n, "className", "") or "") == "answer-next-row"]
    assert len(row) == 1
    assert len(next_chips(row[0])) == MAX_FOLLOWUPS


def test_the_same_question_is_never_offered_twice():
    """The chip's id IS its question text, so a repeat is a duplicate Dash id —
    a hard error, not a repeated chip."""
    chips = next_chips(answer_with_followups(["Why?", "Why?", "And by product?"]))
    assert [c.id["q"] for c in chips] == ["Why?", "And by product?"]


def test_an_answer_with_no_followups_offers_nothing():
    assert next_questions([]) is None
    assert next_questions(["", "   "]) is None
    assert next_chips(answer_with_followups([])) == []


def test_a_followup_says_that_clicking_it_asks_the_question():
    """A starter LOADS its question into the composer; these SEND it. Two
    controls that look alike and behave differently is the trap."""
    lead = next_chips(answer_with_followups())[0]
    assert any("answer-next-go" in (getattr(n, "className", "") or "")
               for n in walk(lead))


def test_the_separate_block_under_the_answer_is_gone():
    """Both halves: the component and the styles that drew it."""
    import ui.components.chatbot as chatbot

    assert not hasattr(chatbot, "followup_suggestions")
    base = Path("assets/style.css").read_text(encoding="utf-8")
    assert ".followup-block" not in base and ".followup-row" not in base


def test_the_row_reads_on_the_cards_own_left_edge():
    """It used to be right-aligned against a card that is left-aligned
    throughout, so it read as a control from somewhere else."""
    rule = rule_for(CHAT_CSS, ".answer-next")
    assert "justify-content: flex-end" not in rule
    assert "border-top" in rule  # the answer ends before you are sent onward


# ── the analysis panel ───────────────────────────────────────────────────────


def _history(**answer):
    base = {"type": "AIMessage", "content": "Premium grew.", "question": "Why?"}
    base.update(answer)
    return {"messages": [{"type": "HumanMessage", "content": "Why?"}, base]}


def test_the_panel_follows_the_newest_answer_that_produced_evidence():
    history = _history(contribution=CONTRIBUTION)
    target = dock_target(history, None)
    assert target is not None and target.idx == 1 and not target.pinned


def test_an_answer_with_no_evidence_does_not_become_the_panels_subject():
    assert dock_target(_history(), None) is None
    assert dock_target({"messages": []}, None) is None


def test_a_pin_holds_the_panel_on_one_answer():
    history = _history(contribution=CONTRIBUTION)
    target = dock_target(history, 1)
    assert target is not None and target.pinned


def test_a_stale_pin_falls_back_rather_than_emptying_the_panel():
    """A pin left pointing at a conversation that has been replaced."""
    history = _history(contribution=CONTRIBUTION)
    target = dock_target(history, 47)
    assert target is not None and not target.pinned


def test_the_panel_and_the_card_cannot_collide_over_an_id():
    """The same evidence renders twice on one page, so the ids must not clash.

    Two result sets, because a single view needs no tabs and would mint no id at
    all — and it is exactly the tabs and the Chart/Data switches that a duplicate
    would break, by handing one MATCH callback two components to answer for.
    """
    history = _history()
    history["messages"].append(
        {"type": "Evidence", "views": [
            {"rows": [{"product_line": "Property", "premium": 56}]},
            {"rows": [{"country": "Canada", "premium": 41}]},
        ]}
    )
    target = dock_target(history, None)
    assert target is not None and len(target.views) == 2

    dock_ids = [
        getattr(n, "id", None) for n in walk(dock_body(target))
        if isinstance(getattr(n, "id", None), dict)
    ]
    assert dock_ids, "the panel rendered nothing with an id"
    assert all(str(i.get("idx", "")).startswith(DOCK_NS) for i in dock_ids)

    # …and the transcript's copy of the same evidence keeps plain integer ids.
    card = ai_message(
        "Premium grew 12%. Property led it.", True, idx=1, shape="analyst",
        evidence=target.views, pane_ids=[0, 1],
    )
    card_ids = [
        n.id for n in walk(card)
        if isinstance(getattr(n, "id", None), dict) and "idx" in n.id
    ]
    assert card_ids and not any(
        str(i["idx"]).startswith(DOCK_NS) for i in card_ids
    )


def test_the_panel_says_whether_it_is_following_or_held():
    following = dock_body(dock_target(_history(contribution=CONTRIBUTION), None))
    assert "Latest" in str(following)
    held = dock_body(dock_target(_history(contribution=CONTRIBUTION), 1))
    assert "analysis-unpin" in ids(held)


def test_answers_do_not_offer_a_pin_to_a_removed_sidebar():
    with_evidence = ai_message(
        "Premium grew 12%. Property led it.", True, idx=1, shape="analyst",
        contribution=CONTRIBUTION,
    )
    pins = [
        n for n in walk(with_evidence)
        if isinstance(getattr(n, "id", None), dict)
        and n.id.get("type") == "answer-pin"
    ]
    assert pins == []

    bare = ai_message("Premium grew.", False, idx=1)
    assert not [
        n for n in walk(bare)
        if isinstance(getattr(n, "id", None), dict)
        and n.id.get("type") == "answer-pin"
    ]


def test_chat_page_has_one_transcript_and_one_evidence_panel():
    """The panel is back, without the old narrow-screen view switch."""
    page = chatbot_page("jash")
    assert {"chat-workspace", "chat-box", "chat-loading", "chat-cursor"} <= ids(page)
    assert {"analysis-dock", "analysis-dock-body", "analysis-pin"} <= ids(page)
    assert not {"chat-view-switch", "analysis-view"} & ids(page)


def test_evidence_is_shown_in_one_place_at_every_width():
    """Wide with the panel open: the panel, and the card hides its copy. Narrower,
    or collapsed: the card, and the panel is not drawn. Never both."""
    v3 = Path("assets/va_shell_chat_v3.css").read_text(encoding="utf-8")
    wide = re.search(r"@media \(min-width: 1280px\) \{(.*?)\n\}", v3, re.S).group(1)
    narrow = re.search(r"@media \(max-width: 1279\.98px\) \{(.*?)\n\}", v3, re.S).group(1)
    assert ":not(.dock-hidden) .answer-v4 .answer-evidence" in wide
    assert ":not(.dock-hidden) .answer-evidence-chip" in wide
    assert ".analysis-dock" in narrow and "display: none !important" in narrow


def narrow_block(css: str, width: int) -> str:
    """The declarations inside one max-width media query."""
    match = re.search(
        r"@media \(max-width: " + str(width) + r"px\) \{(.*?)\n\}\n", css, re.S
    )
    assert match, f"no {width}px breakpoint"
    return match.group(1)


def test_neither_column_is_unmounted_when_the_other_is_showing():
    """Hidden, not unmounted — a switch that unmounts loses every chart, every
    open drawer and the half-typed question."""
    block = narrow_block(CHAT_CSS, 1024)
    assert ".chat-workspace.show-chat .analysis-dock { display: none; }" in block
    # The Analysis view hides the TRANSCRIPT, not the whole column: the chart is
    # usually what prompts the next question, so the composer stays put.
    assert ".chat-workspace.show-analysis .chat-row { display: none; }" in block
    assert ".chat-workspace.show-analysis .chat-column { display: none; }" not in block


# ── the composer names what it does ──────────────────────────────────────────


def test_the_tools_menu_is_labelled():
    page = chatbot_page("jash")
    menu = next(n for n in walk(page) if getattr(n, "id", None) == "composer-add-menu")
    assert "Tools" in str(menu.label)
    assert menu.toggleClassName == "composer-tool-btn"
    assert {"menu-pitch-builder", "menu-boardroom-mode"} <= ids(menu)
    assert "menu-custom-peers" not in ids(menu)


def test_the_peer_set_is_stated_even_when_it_is_the_default():
    """A benchmark whose comparison set is invisible is a number you cannot check."""
    default = custom_peers_cue(None)
    assert default is not None
    assert "Default" in str(default)
    assert "custom-peers-edit" in ids(default)
    # Nothing to clear, so no clear button.
    assert "custom-peers-clear" not in ids(default)


def test_a_pinned_peer_set_says_how_many_and_for_whom():
    cue = custom_peers_cue({"carrier": "Zurich", "peers": list("ABCDE"), "flow": "gpr"})
    assert "5 custom · Zurich" in str(cue)
    assert "custom-peers-clear" in ids(cue)


# ── the first question is the point of the first screen ──────────────────────


def test_the_greeting_does_not_fill_the_screen():
    """The badge, the display-size greeting and the three-line blurb are gone."""
    hero = welcome_hero("Jash")
    assert not any("welcome-badge" in c for c in classes(hero))
    title = rule_for(CHAT_CSS, ".welcome-title")
    largest = float(re.search(r"clamp\([^,]+,[^,]+,\s*([\d.]+)px\)", title).group(1))
    assert largest <= 28, f"the greeting is still {largest}px"


def analyst_screen(hero):
    """The Analyst welcome screen (Chat mode has its own, mounted beside it)."""
    return next(n for n in walk(hero) if "welcome-mode-analyst" in (getattr(n, "className", "") or ""))


def test_the_starters_are_outcomes_and_they_load_rather_than_send():
    hero = welcome_hero("Jash")
    outcomes = texts(analyst_screen(hero), "starter-chip-outcome")
    assert outcomes == ["Carrier performance review", "Explain a premium movement",
                        "Benchmark against peers", "Find growth whitespace",
                        "Broker sentiment pulse", "Meeting prep brief"]
    kinds = {
        n.id["type"] for n in walk(hero)
        if isinstance(getattr(n, "id", None), dict)
    }
    assert kinds == {"starter-chip"}, "a starter still fires the question"


def test_the_starters_still_show_the_question_they_will_ask():
    questions = texts(welcome_hero("Jash"), "starter-chip-question")
    assert all(q.endswith("?") or len(q) > 20 for q in questions)


def test_the_empty_state_sits_next_to_the_composer():
    style_css = Path("assets/style.css").read_text(encoding="utf-8")
    assert "justify-content: flex-end" in rule_for(
        style_css, ".chat-bot-text-area:has(.welcome-hero)"
    )


def test_the_placeholder_no_longer_types_at_the_reader():
    js = Path("assets/typewriter.js").read_text(encoding="utf-8")
    assert "setInterval" not in js and "setTimeout" not in js


# ── narrow screens ───────────────────────────────────────────────────────────


def test_the_rail_becomes_a_drawer_below_the_desktop_breakpoint():
    block = narrow_block(SHELL_CSS, 1024)
    assert "position: absolute" in block
    assert "translateX(-100%)" in block


def test_the_drawer_can_be_opened_and_closed_without_the_rail_on_screen():
    """Its own toggle goes off-screen with it, so there must be another way in."""
    from ui.shell.layout import app_shell

    shell = app_shell(1, "jash", "chat")
    toggles = {
        n.id["rail"] for n in walk(shell)
        if isinstance(getattr(n, "id", None), dict)
        and n.id.get("type") == "va-rail-toggle"
    }
    assert {"navbar", "scrim"} <= toggles


def test_the_scrim_is_inert_while_the_rail_is_a_column():
    assert "pointer-events: none" in rule_for(SHELL_CSS, ".va-rail-scrim")


# ── the question, and getting it back ────────────────────────────────────────


QUESTION = "What is Zurich's premium in Singapore?"


def user_turn():
    return user_message(QUESTION, ts="2026-09-19T16:14:00", initial="Jash")


def test_a_question_can_be_copied():
    """The reader's own side gets the affordance the answer has."""
    from dash import dcc

    clips = [n for n in walk(user_turn()) if isinstance(n, dcc.Clipboard)]
    assert [c.content for c in clips] == [QUESTION]


def test_the_copy_sits_in_the_footer_row_not_over_the_bubble():
    """An absolute chip lands on the first line of a short question.

    `answer_footer` moved its own copy control into its action row for exactly
    this reason; the reader's turn had been left behind.
    """
    turn = user_turn()
    bubble = next(n for n in walk(turn)
                  if "user-message" in (getattr(n, "className", "") or ""))
    footer = next(n for n in walk(turn)
                  if (getattr(n, "className", "") or "") == "turn-footer")
    assert "user-copy" not in " ".join(classes(bubble))
    assert "user-copy" in " ".join(classes(footer))


def test_the_copy_is_visible_against_the_bubble_it_belongs_to():
    """The defect itself: a white chip, left over from when the bubble was navy.

    The Prism surface repainted the user bubble pale blue, and nothing repainted
    the chip — so it was there, and invisible, on every question in the
    transcript.
    """
    rule = rule_for(CHAT_CSS, ".user-copy")
    assert "position: static" in rule
    assert "opacity: 1" in rule
    assert "var(--va-ink-" in rule
    assert "#fff" not in rule.lower() and "255, 255, 255" not in rule


def test_the_old_white_chip_rule_is_gone():
    """Left in place it would keep winning on any turn that still rendered it."""
    base = Path("assets/style.css").read_text(encoding="utf-8")
    assert ".user-message .msg-copy" not in base


# ── evidence gets the width its shape needs ──────────────────────────────────


def _view(*, chart):
    from ui.evidence import EvidenceView

    return EvidenceView(
        label="By product",
        columns=["Product_Line", "Premium", "Share of wallet", "Rank"],
        records=[{"Product_Line": "Property", "Premium": 56.0,
                  "Share of wallet": 28.4, "Rank": 2}],
        figure={"data": [], "layout": {}} if chart else None,
    )


def _classes_in_order(message) -> list:
    return [getattr(n, "className", "") or "" for n in walk(message)]


def _answer_with(view, content="Premium grew 12%. Property led it."):
    return ai_message(
        content, True, idx=1, shape="analyst",
        evidence=[view], card_idx=1, pane_ids=[1],
    )


def test_the_answer_reads_summary_then_analysis_then_evidence():
    """Full-width bands in a business reader's order — nothing in a half column."""
    order = [c for c in _classes_in_order(_answer_with(_view(chart=True)))
             if c in ("answer-summary", "answer-analysis", "answer-evidence")]
    assert order == ["answer-summary", "answer-analysis", "answer-evidence"]
    assert not any("answer-split" in c for c in _classes_in_order(_answer_with(_view(chart=False))))


def test_titled_parts_become_numbered_takeaways_and_actions_the_next_step():
    content = ("Premium grew 12%.\n\n### Where the growth came from\n- Property\n\n"
               "### Against the peer set\n- Rank 2\n\n### What it means\n- Defend Property")
    classes = _classes_in_order(_answer_with(_view(chart=True), content))
    rows = [c for c in classes if c.startswith("takeaway tone-")]
    assert rows == ["takeaway tone-default", "takeaway tone-default"]
    # "What it means" is not a third takeaway: it is the recommended next step,
    # drawn after the evidence.
    assert classes.index("answer-next-step") > classes.index("answer-evidence")


def test_the_summary_prose_keeps_a_readable_measure():
    """The bands are full width; the sentences inside them are not."""
    rule = rule_for(V2_CSS, ".chatbot-area .answer-v3 .answer-headline")
    assert "max-width" in rule and "ch" in rule
