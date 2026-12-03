import logging
import uuid
from copy import deepcopy
from functools import partial
from pathlib import Path
from datetime import datetime
from io import BytesIO

import pandas as pd
from langchain_core.messages import HumanMessage, AIMessage
from langgraph.types import Command
from typing_extensions import Any, Optional


from dash import (
    Input,
    Output,
    State,
    callback,
    callback_context,
    dcc,
    html,
    no_update,
    ctx,
    clientside_callback,
    ALL,
    MATCH,
    NoUpdate,
)


from dash import dash_table
import dash_bootstrap_components as dbc
from dash.development.base_component import Component

from core.answers import commands as slash_commands
from core.answers import drivers as answer_drivers
from core.answers import provenance as answer_provenance
from core.peers import count_peers, peer_shortfall_note, peers_are_enough
from core.scope import chips_from_state, chips_to_dicts
from ui.components.answer_actions import feedback_ack, is_finding
from ui.components.provenance import dataset_label
from ui.components.turn import now_stamp
from ui.components.chatbot import (
    clarify_card,
    clarify_answer_label,
    clarify_questions_of,
    ai_message,
    user_message,
    welcome_hero,
    boardroom_mode_cue,
    custom_peers_cue,
)

# Editable Boardroom builder package. Importing `boardroom_callbacks` registers all
# edit-mode callbacks (side effect). `render_boardroom_document` replaces the old
# read-only card; `build_boardroom_document` turns a digest into an editable doc.
from ui.boardroom.figures import figures_for_specs as boardroom_figures_for_specs
from ui.boardroom.render import render_document as render_boardroom_document
from ui.boardroom.builder import build_document_from_digest as build_boardroom_document
from ui.boardroom import callbacks as boardroom_callbacks  # noqa: F401  (registers callbacks)

# Decision Board package. Importing `decision_callbacks` registers its CRUD +
# view-router callbacks (side effect). Separate from chat/agent memory by design.
from ui.decisions import callbacks as decision_callbacks  # noqa: F401  (registers callbacks)

# The analysis panel: which answer it holds, whether it is open, and which column
# is on screen when the two do not fit side by side.
from ui.shell.layout import app_shell
from studio.authoring.layout import landing_view
from ui.shell.tabs import DEFAULT_TAB, resolve_tab
from core.auth import session as auth_session
from core.auth.settings import LOGOUT_PATH, sso_enabled
from ui.components.sidebar import login_screen, conversation_list_children
from ui.shell.busy import BUSY_SIGNIN, busy_running
from ui.progress import advance as advance_progress, label_of, step_for
from core.run_trace import RunRecorder, UsageCallbackHandler
from ui.components.run_meta import conversation_usage
from core.store.run_traces import recent_traces, save_trace, usage_summary
from ui.components.usage_panel import usage_body
from core.store.users import get_or_create_user
from core.usage_metrics import (
    actor_for_app_user,
    chat_turn_event,
    last_question_and_reply,
    record_usage,
)
from core.store.conversations import (
    list_conversations,
    save_conversation,
    load_conversation,
    delete_conversation,
    save_chat_edit,
    toggle_conversation_pin,
)
from core.memory.episodic import episodic_store
from core.memory import semantic
from core.memory.focus import scope_from_chips, user_focus
from core.memory.suggestions import (
    generate_starter_questions,
    invalidate as invalidate_suggestions,
)
from core.backend import (
    LangGraph,
    AgentState,
    PitchAgentState,
    GeneralFunctions,
    Initialization,
    PitchBuilderWorkflow,
)
from ui.components.contribution import contribution_panel
from ui.components.evidence import evidence_panel
from ui.evidence import build_views
from core.agents.common.chart_spec import normalize_chart_spec
from core.analytics.tools.rows import kinds_from_digest
from core.agents.common.directives import answer_shape
from core.memory.feedback_reasons import (
    FREE_TEXT_REASON,
    is_valid as is_valid_reason,
    reason_label,
)
from sqlalchemy import inspect, text
from document_builder.report_generator import (
    get_theme,
    frame_theme_questions,
    build_pitch_report_docx,
)

from logger import get_logger

from config.callbacks_config import (
    PITCH_COLUMN_MAP,
    PREFFERED_PITCH_CARRIER,
    PREFFERED_PITCH_COUNTRY,
)
from config.db_config import engine
from ui.helper import (
    distinct_pitch_countries,
    distinct_pitch_carriers,
    distinct_pitch_years,
    default_option_value,
    pitch_cache,
    pitch_cache_key,
    latest_option_value,
    has_pitch_filters,
    distinct_peer_countries,
    distinct_peer_carriers,
)

from document_builder.models import ReportConfig
from ui.jobs import Job, start_job, get_job, cancel_job, discard_job
from ui.chat_turn import TurnRequest, finalize_turn, provisional_transcript
from ui.chat_mode_turn import commit_chat_mode_turn, resume_answer_of, run_chat_mode_turn
from ui.components.chat_mode import conversations_in_mode, plain_answer
from ui import chat_mode_callbacks  # noqa: F401  (registers the Chat | Analyst switch)
from core.chat_mode.deps import make_chat_deps
from ui import chat_navigation  # noqa: F401  (registers scoped event reducers)
from ui import context_indicator  # noqa: F401  (registers the composer's context ring)
from ui import analysis  # noqa: F401  (registers the evidence panel)
from core.streaming import TokenStreamHandler, JobCancelled

#  ── Logger ────────────────────────────────────────────────────────────────────────────────────────

logger = get_logger(__name__)

# ── STATE OBJECT INITIALIZATION ──────────────────────────────────────────────────────────────────────

langgraph = LangGraph()
#: Builds Chat mode's dependencies per turn; the browser fixture swaps it out.
chat_deps_factory = make_chat_deps
pitch_workflow = PitchBuilderWorkflow()


# ── JS TO AUTO SCROLL CHAT  ───────────────────────────────────────────────────────────────────────────

clientside_callback(
    """
    function(children, draft, editMode, cursor) {
        // While the user is editing a Boardroom card, the chat repaints on every
        // tweak — don't yank the viewport to the bottom mid-edit.
        if (editMode) {
            return window.dash_clientside.no_update;
        }
        const el = document.getElementById('chat-viewport');
        if (!el) {
            return window.dash_clientside.no_update;
        }
        // An empty chat is read from the greeting down, never from its bottom.
        if (el.querySelector && el.querySelector('#chat-box .welcome-hero')) {
            el.__chatThread = (cursor || {}).thread_id || null;
            requestAnimationFrame(() => { el.scrollTop = 0; });
            return window.dash_clientside.no_update;
        }
        // One-time: track whether the user is pinned to the bottom. Once they
        // scroll up we stop auto-following the live stream so they can read
        // earlier messages while the answer keeps generating; returning near the
        // bottom re-pins. Without this, every ~350ms streaming tick re-snapped to
        // the bottom and the chat felt "stuck" / un-scrollable mid-answer.
        if (!el.__stickWired) {
            el.__stickWired = true;
            el.__stick = true;
            el.addEventListener('scroll', function () {
                const dist = el.scrollHeight - el.scrollTop - el.clientHeight;
                el.__stick = dist < 140;
            }, {passive: true});
        }
        // Only an explicit navigation or a new user question re-pins the chat.
        // Answers, edits and repeated renders preserve the reader's position.
        const thread = (cursor || {}).thread_id || null;
        const questions = el.querySelectorAll('.turn-user').length;
        const answers = el.querySelectorAll('#chat-box .turn-assistant');
        const sameThread = thread === el.__chatThread;
        // A NEW answer in the conversation being read: bring its top into view
        // so the reader starts at the insight, not at the bottom of a long card.
        const card = answers.length ? answers[answers.length - 1] : null;
        if (sameThread && card && card.getBoundingClientRect
                && answers.length > (el.__chatAnswers || 0) && el.__chatAnswers !== undefined) {
            el.__chatAnswers = answers.length;
            el.__chatQuestions = questions;
            el.__stick = false;
            requestAnimationFrame(() => {
                const top = card.getBoundingClientRect().top - el.getBoundingClientRect().top;
                el.scrollTo({top: el.scrollTop + top - 12, behavior: 'smooth'});
            });
            return window.dash_clientside.no_update;
        }
        if (!sameThread || questions > (el.__chatQuestions || 0)) {
            el.__stick = true;
        }
        el.__chatThread = thread;
        el.__chatQuestions = questions;
        el.__chatAnswers = answers.length;
        // Auto-follow is INSTANT. With `scroll-behavior: smooth` on the
        // viewport, a new smooth scroll started every streaming tick (~8 a
        // second) interrupts the one before it, and the transcript shivers in
        // place instead of following the text. One assignment, no animation.
        if (el.__stick) {
            requestAnimationFrame(() => { el.scrollTop = el.scrollHeight; });
        }
        return window.dash_clientside.no_update;
    }
    """,
    Output("chat-box", "data-scroll-anchor"),
    Input("chat-box", "children"),
    Input("live-draft", "children"),
    State("boardroom-edit-mode", "data"),
    State("chat-cursor", "data"),
    prevent_initial_call=True,
)

# ── EDIT AN INSIGHT  ───────────────────────────────────────────────────────────────────────────────
@callback(
    Output("answer-editing", "data"),
    Input({"type": "answer-edit-open", "idx": ALL}, "n_clicks"),
    Input({"type": "answer-edit-cancel", "idx": ALL}, "n_clicks"),
    prevent_initial_call=True,
)
def toggle_answer_edit(_edit_clicks: list, _cancel_clicks: list) -> Any:
    """Open one answer for rewriting, or close the one that is open."""
    triggered = ctx.triggered_id
    if not isinstance(triggered, dict) or not (ctx.triggered and ctx.triggered[0].get("value")):
        return no_update
    if triggered.get("type") == "answer-edit-cancel":
        return None
    return triggered.get("idx")


# Saving happens in two hops. The browser holds the edited HTML, so a clientside
# serialiser turns it back into Markdown and drops it in a store; the server then
# commits it and re-checks the figures. Two hops because only the browser can see
# what was typed, and only the server can persist it.
#
# A RAW string, and it has to be. The body below writes newlines as backslash-n,
# and in a normal Python literal those become REAL line breaks before Dash sees the
# source — so the JS reached the browser with a line break in the middle of a
# string literal and died with "Invalid or unexpected token". A clientside
# function that fails to parse takes every OTHER clientside callback on the page
# down with it (the slash menu, the thinking bar, the chart/table toggle, the
# tour), which is why one escape is worth a paragraph. See the sibling trap in
# the tour navigation below: Dash also drops the backslash of an escaped QUOTE.
clientside_callback(
    r"""
    function(saveClicks, cancelClicks, ids) {
        const ctx = window.dash_clientside.callback_context;
        const trig = ctx.triggered.length ? ctx.triggered[0] : null;
        if (!trig || !trig.value) { return window.dash_clientside.no_update; }
        let id = null;
        try { id = JSON.parse(trig.prop_id.split('.')[0]); }
        catch (e) { return window.dash_clientside.no_update; }
        if (id.type !== 'answer-edit-save') { return window.dash_clientside.no_update; }

        const host = document.querySelector('[data-answer-body="' + id.idx + '"]');
        if (!host) { return window.dash_clientside.no_update; }

        // HTML back to Markdown. Only the marks this product's answers use: the
        // point is that a heading stays a heading and a point stays a point,
        // not a general-purpose converter.
        const inline = function (node) {
            let out = '';
            node.childNodes.forEach(function (child) {
                if (child.nodeType === 3) { out += child.textContent; return; }
                const tag = (child.tagName || '').toLowerCase();
                const inner = inline(child);
                if (tag === 'strong' || tag === 'b') { out += '**' + inner + '**'; }
                else if (tag === 'em' || tag === 'i') { out += '_' + inner + '_'; }
                else if (tag === 'code') { out += '`' + inner + '`'; }
                else if (tag === 'br') { out += '\n'; }
                else { out += inner; }
            });
            return out;
        };

        const lines = [];
        host.childNodes.forEach(function (node) {
            if (node.nodeType === 3) {
                const bare = node.textContent.trim();
                if (bare) { lines.push(bare, ''); }
                return;
            }
            const tag = (node.tagName || '').toLowerCase();
            const text = inline(node).trim();
            if (!text && tag !== 'ul' && tag !== 'ol') { return; }
            if (tag === 'h1') { lines.push('# ' + text, ''); }
            else if (tag === 'h2') { lines.push('## ' + text, ''); }
            else if (tag === 'h3') { lines.push('### ' + text, ''); }
            else if (tag === 'h4') { lines.push('#### ' + text, ''); }
            else if (tag === 'ul' || tag === 'ol') {
                node.querySelectorAll('li').forEach(function (li, i) {
                    const bullet = tag === 'ol' ? (i + 1) + '. ' : '- ';
                    const point = inline(li).trim();
                    if (point) { lines.push(bullet + point); }
                });
                lines.push('');
            }
            else { lines.push(text, ''); }
        });

        const markdown = lines.join('\n').replace(/\n{3,}/g, '\n\n').trim();
        return {idx: id.idx, markdown: markdown, at: Date.now()};
    }
    """,
    Output("answer-edit-buffer", "data"),
    Input({"type": "answer-edit-save", "idx": ALL}, "n_clicks"),
    Input({"type": "answer-edit-cancel", "idx": ALL}, "n_clicks"),
    State({"type": "answer-body", "idx": ALL}, "id"),
    prevent_initial_call=True,
)


@callback(
    Output("chat-store", "data", allow_duplicate=True),
    Output("answer-editing", "data", allow_duplicate=True),
    Input("answer-edit-buffer", "data"),
    State("chat-store", "data"),
    prevent_initial_call=True,
)
def save_answer_edit(buffer: dict[str, Any], chat_history: dict[str, Any]) -> tuple[Any, Any]:
    """Commit an in-place edit, and re-check its figures against the same rows.

    The verification badge must describe what is ON SCREEN. An answer somebody
    rewrote keeping a badge earned by the text it replaced would be the panel
    lying, so the figure check runs again over the new prose — type a number the
    data does not contain and it says so, exactly as it would for the model.
    """
    edited = str((buffer or {}).get("markdown") or "").strip()
    idx = (buffer or {}).get("idx")
    if not edited or idx is None:
        return no_update, None

    chat_history = chat_history or {}
    answer = _answer_at(chat_history, idx)
    if not answer or edited == (answer.get("content") or "").strip():
        return no_update, None

    answer["content"] = edited
    answer["edited"] = True
    if answer.get("provenance"):
        answer["provenance"] = answer_provenance.reverify(
            answer["provenance"], edited, _rows_for_answer(chat_history, idx)
        )
    return chat_history, None


# ── GUIDED TOUR  ───────────────────────────────────────────────────────────────────────────────────
# Opening and closing is a server callback (one click, no cost); MOVING through
# the steps is clientside, because a tour that waits for a round trip between
# screens is a tour people abandon halfway.
@callback(
    Output("tour-modal", "is_open", allow_duplicate=True),
    Input("tour-open", "n_clicks"),
    Input("tour-close", "n_clicks"),
    State("tour-modal", "is_open"),
    prevent_initial_call=True,
)
def toggle_tour(open_clicks: int, close_clicks: int, is_open: bool) -> bool:
    """Open from the navbar, close from the ✕."""
    triggered = ctx.triggered_id
    if triggered == "tour-open":
        return True
    if triggered == "tour-close":
        return False
    return bool(is_open)


clientside_callback(
    """
    function(nextClicks, backClicks, dotClicks, chapterClicks, styles, dotIds, chapterIds) {
        const ctx = window.dash_clientside.callback_context;
        const trig = ctx.triggered.length ? ctx.triggered[0] : null;
        const noUpdate = window.dash_clientside.no_update;
        if (!trig || !trig.value) { return noUpdate; }
        const total = styles.length;
        // Which step is showing is read off the styles this callback already
        // receives as State. It used to be a document.querySelector built by
        // string concatenation, which needed quotes inside quotes -- and Dash
        // drops the backslash of an escaped quote when it inlines a clientside
        // function into the page, so that line reached the browser as a syntax
        // error and took every clientside callback on the page down with it.
        let current = 0;
        for (let i = 0; i < total; i++) {
            const style = styles[i] || {};
            if (!style.display) { current = i; break; }
        }
        const id = trig.prop_id.split('.')[0];
        // On the last step the forward button says "Done", so it has to DO that
        // — a button that reads as finished and then does nothing is worse than
        // no button. Closing is an output of this callback for that reason.
        const finishing = (id === 'tour-next' && current === total - 1);
        let target = current;
        if (id === 'tour-next') { target = Math.min(current + 1, total - 1); }
        else if (id === 'tour-back') { target = Math.max(current - 1, 0); }
        else {
            try { target = JSON.parse(id).index; }
            catch (e) { return noUpdate; }
        }
        // A chapter in the rail is the step it starts at, so a chapter jump and a
        // dot jump are the same move with a different label on it.
        const starts = (chapterIds || []).map(function (id) { return id.index; });
        let chapter = 0;
        for (let i = 0; i < starts.length; i++) {
            if (starts[i] <= target) { chapter = i; }
        }
        return [
            styles.map(function (_, i) { return i === target ? {} : {display: 'none'}; }),
            dotIds.map(function (_, i) {
                return 'tour-dot' + (i === target ? ' active' : '');
            }),
            starts.map(function (_, i) {
                return 'tour-rail-item' + (i === chapter ? ' active' : '');
            }),
            {width: (100 * (target + 1) / total).toFixed(2) + '%'},
            target === 0,
            target === total - 1 ? 'Done' : 'Next',
            finishing ? false : noUpdate
        ];
    }
    """,
    Output({"type": "tour-step", "index": ALL}, "style"),
    Output({"type": "tour-dot", "index": ALL}, "className"),
    Output({"type": "tour-chapter", "index": ALL}, "className"),
    Output("tour-progress", "style"),
    Output("tour-back", "disabled"),
    Output("tour-next", "children"),
    Output("tour-modal", "is_open", allow_duplicate=True),
    Input("tour-next", "n_clicks"),
    Input("tour-back", "n_clicks"),
    Input({"type": "tour-dot", "index": ALL}, "n_clicks"),
    Input({"type": "tour-chapter", "index": ALL}, "n_clicks"),
    State({"type": "tour-step", "index": ALL}, "style"),
    State({"type": "tour-dot", "index": ALL}, "id"),
    State({"type": "tour-chapter", "index": ALL}, "id"),
    prevent_initial_call=True,
)


# A tour that ends in a working answer is a tour people finish. "Try it" writes
# the question into the composer, switches to Chat (the router's `active-tab`
# store is the supported way in) and closes the dialog — three outputs for one
# click, so the reader lands on a filled prompt box with nothing left to do but
# send it.
clientside_callback(
    """
    function(clicks, ids, questions) {
        const ctx = window.dash_clientside.callback_context;
        const trig = ctx.triggered.length ? ctx.triggered[0] : null;
        const noUpdate = window.dash_clientside.no_update;
        const idle = [noUpdate, noUpdate, noUpdate];
        if (!trig || !trig.value) { return idle; }
        let index = -1;
        try { index = JSON.parse(trig.prop_id.split('.')[0]).index; }
        catch (e) { return idle; }
        // Only steps that carry a question render a button, so the position in
        // this list is NOT the step index -- it has to be looked up.
        let at = -1;
        for (let i = 0; i < (ids || []).length; i++) {
            if (ids[i].index === index) { at = i; break; }
        }
        if (at < 0) { return idle; }
        // After the modal closes it restores focus to whatever opened it, so the
        // composer has to be focused AFTER that — a 0ms timeout lands too early
        // and the caret never appears in the box the question was just put in.
        const box = document.getElementById('user-input');
        if (box) { setTimeout(function () { box.focus(); }, 260); }
        return [questions[at] || '', 'chat', false];
    }
    """,
    Output("user-input", "value", allow_duplicate=True),
    Output("active-tab", "data", allow_duplicate=True),
    Output("tour-modal", "is_open", allow_duplicate=True),
    Input({"type": "tour-try", "index": ALL}, "n_clicks"),
    State({"type": "tour-try", "index": ALL}, "id"),
    State({"type": "tour-try", "index": ALL}, "title"),
    prevent_initial_call=True,
)


# ── SLASH COMMANDS: FILTER THE MENU, INSERT ON CLICK  ──────────────────────────────────────────────
# Both clientside. The menu is filtered on every keystroke, so a server round
# trip per character would make typing feel heavy — which is exactly the thing a
# shortcut is supposed to fix.
clientside_callback(
    r"""
    function(value, ids) {
        const text = (value || '').replace(/^\s+/, '');
        const open = text.startsWith('/');
        const typed = open ? text.slice(1).split(' ')[0].toLowerCase() : '';
        // Once a space is typed the command is settled; the menu has served its
        // purpose and gets out of the way of the subject being written.
        const settled = open && text.includes(' ');
        const shown = ids.map(function (id) {
            const name = String(id.name || '');
            const match = name.indexOf(typed) === 0;
            return (open && !settled && match) ? {} : {display: 'none'};
        });
        const any = shown.some(function (s) { return !s.display; });
        return [any ? {} : {display: 'none'}, shown];
    }
    """,
    Output("command-menu", "style"),
    Output({"type": "cmd-item", "name": ALL}, "style"),
    Input("user-input", "value"),
    State({"type": "cmd-item", "name": ALL}, "id"),
    prevent_initial_call=True,
)

clientside_callback(
    """
    function(clicks, ids) {
        const ctx = window.dash_clientside.callback_context;
        const trig = ctx.triggered.length ? ctx.triggered[0] : null;
        if (!trig || !trig.value) { return window.dash_clientside.no_update; }
        let name = '';
        try { name = JSON.parse(trig.prop_id.split('.')[0]).name; }
        catch (e) { return window.dash_clientside.no_update; }
        const box = document.getElementById('user-input');
        if (box) { setTimeout(function () { box.focus(); }, 0); }
        return '/' + name + ' ';
    }
    """,
    Output("user-input", "value", allow_duplicate=True),
    Input({"type": "cmd-item", "name": ALL}, "n_clicks"),
    State({"type": "cmd-item", "name": ALL}, "id"),
    prevent_initial_call=True,
)


# ── TOGGLE THINKING BAR + SEND/STOP BUTTON  ─────────────────────────────────────────────────────────────
# Instant, clientside: while a turn is streaming we reveal the status bar and the
# stop button, and hide the send button. No server round-trip so it feels snappy.
clientside_callback(
    """
    function(thinking) {
        const on = !!thinking;
        return [
            {display: 'flex', visibility: on ? 'visible' : 'hidden'},
            {display: on ? 'none' : 'inline-flex'},
            {display: on ? 'inline-flex' : 'none'}
        ];
    }
    """,
    Output("thinking-bar", "style"),
    Output("send-btn", "style"),
    Output("stop-btn", "style"),
    Input("is-thinking", "data"),
)

# ── CHART ↔ DATA VIEW TOGGLE  ───────────────────────────────────────────────────────────────────────
# Instant, clientside: flip a chart between its figure and the underlying rows.
# Pairs each switch with its own chart via MATCH on the shared `idx`.
clientside_callback(
    """
    function(chartClicks, dataClicks) {
        const ctx = window.dash_clientside.callback_context;
        const trig = ctx.triggered.length ? ctx.triggered[0].prop_id : '';
        const showData = trig.indexOf('chart-toggle-data') !== -1;
        return [
            {display: showData ? 'none' : 'block'},
            {display: showData ? 'block' : 'none'},
            showData ? 'chart-view-btn' : 'chart-view-btn active',
            showData ? 'chart-view-btn active' : 'chart-view-btn',
        ];
    }
    """,
    Output({"type": "chart-fig", "idx": MATCH}, "style"),
    Output({"type": "chart-table", "idx": MATCH}, "style"),
    Output({"type": "chart-toggle-chart", "idx": MATCH}, "className"),
    Output({"type": "chart-toggle-data", "idx": MATCH}, "className"),
    Input({"type": "chart-toggle-chart", "idx": MATCH}, "n_clicks"),
    Input({"type": "chart-toggle-data", "idx": MATCH}, "n_clicks"),
    prevent_initial_call=True,
)

# ── EVIDENCE PANEL: SWITCH VIEW  ───────────────────────────────────────────────────────────────────
# Instant, clientside: move between a turn's result sets (premium / survey / each
# analyst cut) inside ONE panel. Which pane is showing is derived from which tab
# was clicked, so there is no store to keep in sync and no server round trip.
clientside_callback(
    """
    function(clicks, tabIds) {
        const ctx = window.dash_clientside.callback_context;
        const trig = ctx.triggered.length ? ctx.triggered[0].prop_id : '';
        let active = 0;
        try {
            active = JSON.parse(trig.split('.')[0]).view;
        } catch (e) {
            return window.dash_clientside.no_update;
        }
        return [
            tabIds.map((_, i) => (i === active ? {} : {display: 'none'})),
            tabIds.map((_, i) => 'ev-tab' + (i === active ? ' active' : '')),
        ];
    }
    """,
    Output({"type": "ev-pane", "idx": MATCH, "view": ALL}, "style"),
    Output({"type": "ev-tab", "idx": MATCH, "view": ALL}, "className"),
    Input({"type": "ev-tab", "idx": MATCH, "view": ALL}, "n_clicks"),
    State({"type": "ev-tab", "idx": MATCH, "view": ALL}, "id"),
    prevent_initial_call=True,
)


# ── PITCH BUILDER CALLBACKS  ───────────────────────────────────────────────────────────────────────────

# 1. -------------------------- TOOGLE PITCH BUILDER BTN ---------------------------------------


@callback(
    Output("pitch-builder-open", "data"),
    Input("menu-pitch-builder", "n_clicks", allow_optional=True),
    Input("pitch-close-btn", "n_clicks"),
    State("pitch-builder-open", "data"),
    prevent_initital_call=True,
)
def toggle_pitch_builder(
    open_clicks: int, close_clicks: int, is_open: bool
) -> bool | NoUpdate:
    """Open the Pitch Builder drawer from the composer "+" menu; close from its X."""

    triggered_id = ctx.triggered_id
    if triggered_id == "menu-pitch-builder" and open_clicks:
        return True
    if triggered_id == "pitch-close-btn" and close_clicks:
        return False
    return no_update


# 2. -------------------------- OPENS PITCH BUILDER SIDEBAR ---------------------------------------


@callback(
    Output("pitch-builder-drawer", "className"),
    Output("pitch-builder-drawer", "style"),
    Output("pitch-builder-backdrop", "style"),
    Output("pitch-builder-panel", "style"),
    Input("pitch-builder-open", "data"),
)
def set_pitch_builder_drawer_class(
    is_open: bool,
) -> tuple[str, dict[str, str], dict[str, str], dict[str, str]]:
    """Function that opens the Pitch Builder Sidebar on btn click"""

    class_name = "pitch-builder-drawer"
    drawer_style = {
        "position": "fixed",
        "inset": 0,
        "zIndex": 2000,
        "pointerEvents": "auto" if is_open else "none",
        "visibility": "visible" if is_open else "hidden",
    }
    backdrop_style = {
        "position": "absolute",
        "inset": 0,
        "background": "rgba(11, 19, 32, 0.32)",
        "opacity": 1 if is_open else 0,
        "transition": "opacitiy 260ms cubic-bezier(.4, .0, .2, 1)",
    }
    panel_style = {
        "position": "absolute",
        "top": 0,
        "right": 0,
        "width": "min(480px, 96vw)",
        "height": "100vh",
        "overflowY": "auto",
        "background": "linear-gradient(180deg, #ffffff 0%, #f6f8fc 100%)",
        "borderLeft": "1px solid rgba(12, 25, 58, 0.10)",
        "boxShadow": "-24px 0 60px rgba(10, 22, 54, 0.16)",
        "transform": "translate(0)" if is_open else "translateX(100%)",
        "transition": "transform 320ms cubic-bezier(.16, .84, .44, 1)",
    }

    if is_open:
        return (
            f"{class_name} pitch-builder-drawer-open",
            drawer_style,
            backdrop_style,
            panel_style,
        )

    return class_name, drawer_style, backdrop_style, panel_style


@callback(
    Output("boardroom-mode-store", "data"),
    Input("menu-boardroom-mode", "n_clicks", allow_optional=True),
    Input("boardroom-mode-clear", "n_clicks", allow_optional=True),
    State("boardroom-mode-store", "data"),
    prevent_initial_call=True,
)
def toggle_boardroom_mode(
    menu_clicks: int, clear_clicks: int, is_on: bool
) -> bool | NoUpdate:
    """Flip Boardroom Mode on/off from the composer menu (or the cue's clear button).

    When on, `launch_new_job` passes `boardroom_mode=True` into the graph and the
    terminal `boardroom_node` produces the dashboard digest for the next answer.
    """
    triggered_id = ctx.triggered_id
    if triggered_id == "boardroom-mode-clear" and clear_clicks:
        return False
    if triggered_id == "menu-boardroom-mode" and menu_clicks:
        return not bool(is_on)
    return no_update


@callback(
    Output("boardroom-mode-cue", "children"),
    Input("boardroom-mode-store", "data"),
)
def render_boardroom_mode_cue(is_on: bool):
    """Show a composer pill while Boardroom Mode is armed for the next answer."""
    return boardroom_mode_cue(bool(is_on))


# The Boardroom's chapter switch (tabs + previous/next) is a clientside callback in
# ui.boardroom.callbacks, beside the rest of the board's interaction.


# ════════════════════════════ CUSTOM PEERS ════════════════════════════════════
# A session-scoped, hand-picked peer set. Opened from the composer "+" menu; the
# selection is stored inside chat-store ("custom_peers") so it persists per
# conversation via save_conversation/open_conversation. A composer cue shows it is
# active. The graph (see core.graph) injects it into peer SQL and runs a HITL gate
# when the user later asks about a different carrier.


@callback(
    Output("custom-peers-open", "data"),
    Input("menu-custom-peers", "n_clicks", allow_optional=True),
    Input("custom-peers-edit", "n_clicks", allow_optional=True),
    Input("custom-peers-cancel", "n_clicks", allow_optional=True),
    Input("custom-peers-apply", "n_clicks", allow_optional=True),
    State("custom-peers-open", "data"),
    prevent_initial_call=True,
)
def toggle_custom_peers_modal(
    open_clicks: int, edit_clicks: int, cancel_clicks: int, apply_clicks: int, is_open: bool
) -> bool | NoUpdate:
    """Open the Custom Peers dialog from the "+" menu or the cue; close on cancel/apply.

    Guard every branch on a *truthy* n_clicks: the `allow_optional` inputs fire a
    spurious callback as they mount, with `triggered_id` resolving to one of these
    ids but n_clicks still 0/None. Without the click guard that spurious fire would
    open the dialog on page load.
    """
    triggered = ctx.triggered_id
    if triggered == "menu-custom-peers" and open_clicks:
        return True
    if triggered == "custom-peers-edit" and edit_clicks:
        return True
    if triggered == "custom-peers-cancel" and cancel_clicks:
        return False
    if triggered == "custom-peers-apply" and apply_clicks:
        return False
    return no_update


@callback(
    Output("custom-peers-modal", "is_open"),
    Input("custom-peers-open", "data"),
    prevent_initial_call=True,
)
def render_custom_peers_modal_open(is_open: bool) -> bool:
    # prevent_initial_call so the dialog never writes `is_open` on first mount —
    # it relies on the component's own `is_open=False` default and only reacts to
    # genuine open/close events from the store.
    return bool(is_open)


@callback(
    Output("custom-peers-flow", "value"),
    Input("custom-peers-open", "data"),
    State("chat-store", "data"),
    prevent_initial_call=True,
)
def seed_custom_peers_flow(is_open: bool, chat_history: dict[str, Any]) -> str | NoUpdate:
    """On open, default the data-source radio to the pinned set's flow if editing."""
    if not is_open:
        return no_update
    stored = (chat_history or {}).get("custom_peers") or {}
    return stored.get("flow") or "gpr"


def _peer_option_value(options: list[dict[str, str]], preferred: str | None) -> str | None:
    values = [opt["value"] for opt in options]
    if preferred:
        for value in values:
            if str(value).strip().lower() == str(preferred).strip().lower():
                return value
    return values[0] if values else None


@callback(
    Output("custom-peers-country", "options"),
    Output("custom-peers-country", "value"),
    Input("custom-peers-open", "data"),
    Input("custom-peers-flow", "value"),
    State("chat-store", "data"),
    prevent_initial_call=True,
)
def load_custom_peer_countries(
    is_open: bool, flow: str, chat_history: dict[str, Any]
) -> tuple[Any, Any]:
    """Country options for the chosen data source; prefill the pinned country if editing."""
    if not is_open:
        return no_update, no_update
    options = distinct_peer_countries(flow)
    stored = (chat_history or {}).get("custom_peers") or {}
    preferred = stored.get("country") if stored.get("flow") == flow else None
    return options, _peer_option_value(options, preferred or PREFFERED_PITCH_COUNTRY)


@callback(
    Output("custom-peers-carrier", "options"),
    Output("custom-peers-carrier", "value"),
    Input("custom-peers-open", "data"),
    Input("custom-peers-flow", "value"),
    Input("custom-peers-country", "value"),
    State("chat-store", "data"),
    prevent_initial_call=True,
)
def load_custom_peer_carriers(
    is_open: bool, flow: str, country: str | None, chat_history: dict[str, Any]
) -> tuple[Any, Any]:
    """Subject-carrier options for the country; prefill the pinned carrier if editing."""
    if not is_open or not country:
        return no_update, no_update
    options = distinct_peer_carriers(flow, country)
    stored = (chat_history or {}).get("custom_peers") or {}
    preferred = (
        stored.get("carrier")
        if stored.get("flow") == flow and stored.get("country") == country
        else None
    )
    return options, _peer_option_value(options, preferred or PREFFERED_PITCH_CARRIER)


@callback(
    Output("custom-peers-list", "options"),
    Output("custom-peers-list", "value"),
    Input("custom-peers-open", "data"),
    Input("custom-peers-flow", "value"),
    Input("custom-peers-country", "value"),
    Input("custom-peers-carrier", "value"),
    State("chat-store", "data"),
    prevent_initial_call=True,
)
def load_custom_peer_list(
    is_open: bool,
    flow: str,
    country: str | None,
    carrier: str | None,
    chat_history: dict[str, Any],
) -> tuple[Any, Any]:
    """Every other carrier/group in the country as selectable peers (subject excluded)."""
    if not is_open or not country:
        return no_update, no_update
    all_carriers = distinct_peer_carriers(flow, country)
    subject = (carrier or "").strip().lower()
    options = [opt for opt in all_carriers if opt["value"].strip().lower() != subject]

    # On a fresh open while editing, restore the pinned peers; otherwise reset so a
    # carrier/country/flow change does not carry stale peers across.
    stored = (chat_history or {}).get("custom_peers") or {}
    is_open_event = ctx.triggered_id == "custom-peers-open"
    if (
        is_open_event
        and stored.get("flow") == flow
        and stored.get("country") == country
        and stored.get("carrier") == carrier
    ):
        valid = {opt["value"] for opt in options}
        return options, [p for p in (stored.get("peers") or []) if p in valid]
    return options, []


@callback(
    Output("custom-peers-apply", "disabled"),
    Output("custom-peers-count", "children"),
    Output("custom-peers-min", "children"),
    Input("custom-peers-carrier", "value"),
    Input("custom-peers-list", "value"),
)
def toggle_custom_peers_apply(
    carrier: str | None, peers: list[str] | None
) -> tuple[bool, str, str]:
    """Enable Apply only once a subject carrier and a full peer set are chosen.

    The floor is `core.peers.MIN_CUSTOM_PEERS`, the same rule Studio's setup form
    enforces: a benchmark of one or two carriers is close enough to naming them,
    which carrier-facing output may not do. Apply stays disabled below it and the
    dialog says how many more are needed.
    """
    peers = peers or []
    count = f" ({count_peers(peers)} selected)" if peers else ""
    shortfall = peer_shortfall_note(peers)
    return (not (carrier and peers_are_enough(peers))), count, shortfall


@callback(
    Output("chat-store", "data", allow_duplicate=True),
    Output("trigger-resume", "data", allow_duplicate=True),
    Output("is-thinking", "data", allow_duplicate=True),
    Input("custom-peers-apply", "n_clicks"),
    State("custom-peers-flow", "value"),
    State("custom-peers-country", "value"),
    State("custom-peers-carrier", "value"),
    State("custom-peers-list", "value"),
    State("chat-store", "data"),
    prevent_initial_call=True,
)
def apply_custom_peers(
    n_clicks: int,
    flow: str,
    country: str | None,
    carrier: str | None,
    peers: list[str] | None,
    chat_history: dict[str, Any],
) -> tuple[Any, Any, Any]:
    """Pin the selected peer set into chat-store; if a mismatch HITL is pending,
    treat this as the "Pick new peers" answer and resume the paused thread."""
    if not n_clicks or not carrier or not peers:
        return no_update, no_update, no_update

    chat_history = chat_history or {}
    new_peers = {
        "flow": flow,
        "country": country,
        "carrier": carrier,
        "peers": list(peers),
    }
    chat_history["custom_peers"] = new_peers

    # "Pick new peers" path: a carrier-mismatch card is awaiting an answer — drop
    # it, record the choice, and resume the graph with the freshly chosen set.
    pending_card = next(
        (
            m
            for m in reversed(chat_history.get("messages", []))
            if m.get("type") == "ClarifyCard"
        ),
        None,
    )
    is_mismatch = (
        chat_history.get("awaiting_clarification")
        and pending_card
        and (pending_card.get("payload") or {}).get("kind") == "custom_peer_mismatch"
    )
    if is_mismatch:
        chat_history["messages"] = [
            m for m in chat_history.get("messages", []) if m.get("type") != "ClarifyCard"
        ]
        chat_history["messages"].append(
            {
                "type": "HumanMessage",
                "content": "Use my new custom peers",
                "rephrased_content": None,
            }
        )
        chat_history["pending_clarification_answer"] = {
            "action": "use_custom",
            "custom_peers": new_peers,
        }
        chat_history["followups"] = []
        return chat_history, True, True

    return chat_history, no_update, no_update


@callback(
    Output("custom-peers-cue", "children"),
    Input("chat-store", "data"),
)
def render_custom_peers_cue(chat_history: dict[str, Any]):
    """Show the composer pill whenever a custom peer set is pinned."""
    return custom_peers_cue((chat_history or {}).get("custom_peers"))


@callback(
    Output("chat-store", "data", allow_duplicate=True),
    Input("custom-peers-clear", "n_clicks"),
    State("chat-store", "data"),
    prevent_initial_call=True,
)
def clear_custom_peers(n_clicks: int, chat_history: dict[str, Any]) -> Any:
    """The cue's ✕ clears the override; peer queries fall back to the Peers table."""
    if not n_clicks:
        return no_update
    chat_history = chat_history or {}
    chat_history.pop("custom_peers", None)
    return chat_history


# 3. -------------------------- LOAD COUNTRY OPTIONS AND VALUE ---------------------------------------


@callback(
    Output("pitch-country", "options"),
    Output("pitch-country", "value"),
    Output("pitch-options-cache", "data"),
    Input("pitch-builder-open", "data"),
    State("pitch-country", "value"),
    State("pitch-options-cache", "data"),
)
def load_pitch_country_options(
    is_open: bool, country: str | None, cache: dict[str, Any]
) -> tuple[list[str] | NoUpdate, str | NoUpdate, dict[str, Any] | NoUpdate]:
    """Updates the country options and selects PREFERRED_COUNTRY"""
    if not is_open:
        return no_update, no_update, no_update

    cache = pitch_cache(cache)
    country_options = cache.get("countries") or distinct_pitch_countries()
    cache["countries"] = country_options

    selection = cache["selection"]
    selected_country = default_option_value(
        country_options,
        country or selection.get("country"),
        PREFFERED_PITCH_COUNTRY,
    )
    selection["country"] = selected_country

    return country_options, selected_country, cache


# 4. -------------------------- LOAD CARRIER OPTIONS AND VALUE ---------------------------------------


@callback(
    Output("pitch-carrier", "options"),
    Output("pitch-carrier", "value"),
    Output("pitch-options-cache", "data", allow_duplicate=True),
    Input("pitch-builder-open", "data"),
    Input("pitch-country", "value"),
    State("pitch-carrier", "value"),
    State("pitch-options-cache", "data"),
    prevent_initial_call=True,
)
def load_pitch_carrier_options(
    is_open: bool, country: str | None, carrier: str | None, cache: dict[str, Any]
) -> tuple[list[str] | NoUpdate, str | NoUpdate, dict[str, Any] | NoUpdate]:
    """Updates the carrier options and selects PREFERRED_CARRIER"""
    if not is_open:
        return no_update, no_update, no_update

    cache = pitch_cache(cache)
    selection = cache["selection"]
    country = country or selection.get("country")
    if not country:
        return no_update, no_update, no_update

    carrier_key = pitch_cache_key(country)
    carrier_options = cache["carriers"].get(carrier_key) or distinct_pitch_carriers(
        country
    )
    cache["carriers"][carrier_key] = carrier_options

    selected_carrier = default_option_value(
        carrier_options,
        carrier or selection.get("carrier"),
        PREFFERED_PITCH_CARRIER,
    )

    selection.update({"country": country, "carrier": selected_carrier})

    return carrier_options, selected_carrier, cache


# 5. -------------------------- LOAD YEAR OPTIONS AND VALUE ---------------------------------------


@callback(
    Output("pitch-year", "options"),
    Output("pitch-year", "value"),
    Output("pitch-options-cache", "data", allow_duplicate=True),
    Input("pitch-builder-open", "data"),
    Input("pitch-country", "value"),
    Input("pitch-carrier", "value"),
    State("pitch-year", "value"),
    State("pitch-options-cache", "data"),
    prevent_initial_call=True,
)
def load_pitch_year_options(
    is_open: bool,
    country: str | None,
    carrier: str | None,
    year: int | None,
    cache: dict[str, Any],
) -> tuple[list[str] | NoUpdate, int | NoUpdate, dict[str, Any] | NoUpdate]:
    """Updates year options and selects the latest year"""
    if not is_open:
        return no_update, no_update, no_update

    cache = pitch_cache(cache)
    selection = cache["selection"]
    country = country or selection.get("country")
    carrier = carrier or selection.get("carrier")
    if not country:
        return no_update, no_update, no_update

    year_key = pitch_cache_key(country, carrier)
    year_options = cache["years"].get(year_key)
    if year_options is None:
        year_options = distinct_pitch_years(country=country, carrier=carrier)
        cache["years"][year_key] = year_options

    if not year_options and country:
        fallback_key = pitch_cache_key(country, "")
        year_options = cache["years"].get(fallback_key)
        if year_options is None:
            year_options = distinct_pitch_years(country=country)
            cache["years"][fallback_key] = year_options

    if not year_options:
        fallback_key = pitch_cache_key("", "")
        year_options = cache["years"].get(fallback_key)
        if year_options is None:
            year_options = distinct_pitch_years()
            cache["years"][fallback_key] = year_options

    selected_year = default_option_value(
        year_options, year or selection.get("year"), latest_option_value(year_options)
    )

    selection.update({"country": country, "carrier": carrier, "year": year})

    return year_options, selected_year, cache


# 6 . -------------------------- DISPLAYS THEME, THEME BASED QUESTIONS  ---------------------------------------


@callback(
    Output("pitch-theme-description", "children"),
    # Output("pitch-questions-heading", "children"),
    Output({"type": "pitch-question", "index": ALL}, "value"),
    Output("pitch-question-section", "style"),
    Input("pitch-theme", "value"),
    Input("pitch-country", "value"),
    Input("pitch-carrier", "value"),
    Input("pitch-year", "value"),
)
def update_pitch_theme(
    theme_key: str, country: str | None, carrier: str | None, year: int
) -> tuple[str, list[str], dict[str, str]]:
    """Displays theme name, and theme specific questions"""
    theme = get_theme(theme_key)
    is_ready = has_pitch_filters(country, carrier, year)
    questions = frame_theme_questions(
        theme_key,
        {"country": country, "carrier": carrier, "year": year},
    )
    section_style = {"display": "block"} if is_ready else {"display": "none"}
    return theme["description"], questions, section_style


# 7 . -------------------------- DISABLES REPORT GENERATION BTN ---------------------------------------


@callback(
    Output("pitch-generate-report-btn", "disabled"),
    Input("pitch-country", "value"),
    Input("pitch-carrier", "value"),
    Input("pitch-year", "value"),
)
def toggle_pitch_generated_button(
    country: str | None, carrier: str | None, year: int | None
) -> bool:
    """Disables the Report Generation btn until country, carrier and year are selected"""
    return not has_pitch_filters(country, carrier, year)


# 8 . -------------------------- UPDATES CACHE ---------------------------------------


@callback(
    Output("pitch-options-cache", "data", allow_duplicate=True),
    Input("pitch-country", "value"),
    Input("pitch-carrier", "value"),
    Input("pitch-year", "value"),
    State("pitch-options-cache", "data"),
    prevent_initial_call=True,
)
def cache_pitch_filter_selection(
    country: str | None, carrier: str | None, year: int | None, cache: dict[str, Any]
) -> dict[str, Any]:
    """Updates the cache data to preserve the selection even after page refresh"""
    cache = pitch_cache(cache)
    cache["selection"].update({"country": country, "carrier": carrier, "year": year})
    return cache


# 9 . -------------------------- REPORT DOWNLOAD AND BACKEND CALLING ---------------------------------------


@callback(
    Output("download-pitch-report", "data"),
    Output("pitch-report-status", "children", allow_duplicate=True),
    Output("pitch-builder-store", "data", allow_duplicate=True),
    Output("pitch-progress-interval", "disabled", allow_duplicate=True),
    Output("pitch-progress-fill", "style", allow_duplicate=True),
    Output("pitch-progress-label", "children", allow_duplicate=True),
    Input("pitch-generate-report-btn", "n_clicks"),
    State("pitch-theme", "value"),
    State("pitch-country", "value"),
    State("pitch-carrier", "value"),
    State("pitch-year", "value"),
    State({"type": "pitch-question", "index": ALL}, "value"),
    State("pitch-builder-store", "data"),
    prevent_initial_call=True,
)
def generate_pitch_report(
    n_clicks: int,
    theme_key: str,
    country: str | None,
    carrier: str | None,
    year: int | None,
    questions: list[str],
    builder_store: dict[str, Any],
) -> tuple[
    dict[str, Any] | NoUpdate,
    Component | NoUpdate,
    dict[str, Any] | NoUpdate,
    bool,
    dict[str, str],
    str,
]:
    # Guard against the spurious fire when the pitch drawer mounts dynamically
    # (it now lives inside the login-gated app shell, so its button appears after
    # the initial page load — and Dash's prevent_initial_call does NOT suppress
    # callbacks whose inputs are added dynamically). Only run on a real click.
    if not n_clicks:
        return no_update, no_update, no_update, no_update, no_update, no_update

    questions = [
        (question or f"Question {index + 1}").strip()
        for index, question in enumerate(questions or [])
    ]
    questions = [question for question in questions if question]

    if not questions:
        return (
            no_update,
            no_update,
            no_update,
            True,
            {"width": "0%"},
            "0% Ready",
        )

    # summary = summarize_filtered_rows(rows)
    filters = {"country": country, "carrier": carrier, "year": year}
    pitch_state = pitch_workflow.trigger_workflow(
        {
            "pitch_theme": theme_key,
            "pitch_theme_label": get_theme(theme_key)["label"],
            "pitch_filters": filters,
            "pitch_questions": questions,
            "pitch_answers": {},
            "pitch_question_results": [],
            "pitch_extracted_insights": [],
        }
    )

    pitch_state: PitchAgentState = {
        "pitch_thread_id": pitch_state.get("pitch_thread_id", ""),
        "pitch_theme": theme_key,
        "pitch_theme_label": get_theme(theme_key)["label"],
        "pitch_filters": filters,
        "messages": [],
        "pitch_answers": pitch_state.get("pitch_answers", {}),
        "pitch_question_results": pitch_state.get("pitch_question_results", []),
        "pitch_extracted_insights": pitch_state.get("pitch_extracted_insights", []),
    }

    pitch_state = pitch_workflow.trigger_report_workflow(pitch_state)

    logger.debug(f" Pitch KPIs : \n {pitch_state.get('pitch_top_kpis')}")

    report_ctx = ReportConfig(
        country=filters.get("country"),
        carrier=filters.get("carrier"),
        year=filters.get("year"),
        question_results=pitch_state.get("pitch_question_results", []),
        filters=pitch_state.get("pitch_filters", {}),
        report_summary=pitch_state.get("pitch_report_summary", ""),
        top_kpis=pitch_state.get("pitch_top_kpis"),
        filename=ReportConfig._safe_filename(f"{carrier}_{country}_{year}.docx"),
        output_path=Path(__file__).parent.parent / "generated_reports",
    )

    output_path = build_pitch_report_docx(ctx=report_ctx)
    logger.debug(f"Output Path is : {output_path}")

    builder_store = builder_store or {}
    builder_store.update(
        {
            "theme": theme_key,
            "filters": filters,
            "pitch_answers": pitch_state["pitch_answers"],
            # "pitch_report_prompt": pitch_state.get("pitch_report_prompt", ""),
            "pitch_report_summary": pitch_state.get("pitch_report_summary", ""),
            "report_path": str(output_path),
        }
    )

    import os

    return (
        dcc.send_file(output_path) if os.path.exists(output_path) else no_update,
        html.Div("Report generated and downloaded.", className="pitch-status-success"),
        builder_store,
        True,
        {"width": "100%"},
        "100% Complete",
    )


# 10. -------------------------- DISPLAY REPORT STATUS ---------------------------------------


@callback(
    Output("pitch-progress-interval", "disabled", allow_duplicate=True),
    Output("pitch-progress-fill", "style", allow_duplicate=True),
    Output("pitch-progress-label", "children", allow_duplicate=True),
    Input("pitch-generated-report-btn", "n_clicks"),
    Input("pitch-progress-interval", "n_intervals"),
    prevent_initial_call=True,
)
def update_pitch_progress(
    generate_clicks: int, ticks: int
) -> tuple[bool | NoUpdate, dict[str, str] | NoUpdate, str | NoUpdate]:
    """Function to update the report generation status bar"""

    triggered_id = ctx.triggered_id
    if triggered_id == "pitch-generate-report-btn" and generate_clicks:
        return False, {"width": "12%"}, "12% Starting"
    if triggered_id != "pitch-progress-interval":
        return no_update, no_update, no_update
    # Spurious fire when the interval mounts dynamically (ticks=0): don't enable
    # the bar or it would start animating on page refresh.
    if not ticks:
        return no_update, no_update, no_update

    pct = min(92, 18 + ((ticks or 0) * 9))
    label = "Reading data"
    if pct >= 42:
        label = "Generating insights"
    if pct >= 72:
        label = "Building report"
    if pct >= 90:
        label = "Finalizing"

    return False, {"width": f"{pct}%"}, f"{pct}% {label}"


# ── CHAT AREA SPECIFIC  ───────────────────────────────────────────────────────────────────────────


# 0. -------------------------- AUTH + APP SHELL ---------------------------------------


def _current_user(user_store: dict[str, Any] | None) -> tuple[Optional[int], str]:
    """Return (user_id, username) from the user-store, or (None, '')."""
    user_store = user_store or {}
    uid = user_store.get("id")
    try:
        uid = int(uid) if uid is not None else None
    except (TypeError, ValueError):
        uid = None
    return uid, (user_store.get("username") or "")


@callback(
    Output("app-root", "children"),
    Input("user-store", "data"),
    State("active-tab", "data"),
    State("rail-collapsed", "data"),
    # Signing in builds ALL FOUR workspaces at once — it lists the user's conversations,
    # generates their starter questions and composes Studio's whole body — so the click
    # used to sit on an unchanged sign-in card for as long as that took.
    running=busy_running(BUSY_SIGNIN),
)
def render_app_root(
    user_store: dict[str, Any] | None,
    active_tab: str | None,
    rails_collapsed: Any,
) -> Component:
    """Login gate: one sign-in covers all four workspaces.

    The shell itself lives in ``ui.shell`` — this callback only decides between the
    sign-in card and the signed-in application.
    """
    user_id, username = _current_user(user_store)
    if user_id is None:
        return login_screen()
    return app_shell(
        user_id, username, resolve_tab(active_tab), bool(rails_collapsed)
    )


def _landing(view: dict[str, Any] | None) -> tuple[str, dict[str, Any]]:
    """Where a sign-in opens: the Studio tab, on Setup — never what was left open.

    Written by the two sign-in callbacks themselves, in the same response as the user,
    so the gate below renders the shell from them. It cannot be a callback on
    ``user-store``: a store rehydrating from browser storage on page load counts as a
    change, so that would send every refresh back to Setup too.
    """
    return DEFAULT_TAB, landing_view(view)


@callback(
    Output("user-store", "data"),
    Output("active-conversation", "data", allow_duplicate=True),
    Output("login-error", "children"),
    Output("active-tab", "data", allow_duplicate=True),
    Output("qs-view", "data", allow_duplicate=True),
    Input("login-submit", "n_clicks"),
    Input("login-username", "n_submit"),
    State("login-username", "value"),
    State("qs-view", "data"),
    prevent_initial_call=True,
)
def handle_login(
    n_clicks: int, n_submit: int, username: str | None, view: dict[str, Any] | None
) -> tuple[Any, ...]:
    """Create-or-fetch the user, seed semantic profile, and sign them in."""
    # `prevent_initial_call` does not cover a component that ARRIVES with a
    # callback's output: the login card is rendered into the shell, so Dash fires
    # this once as it appears and the empty box answered with a validation error.
    # The first thing a new user read was "Please enter a username." before they
    # had a chance to. An error belongs after an attempt, so require one.
    if not (n_clicks or n_submit):
        return no_update, no_update, no_update, no_update, no_update
    username = (username or "").strip()
    if not username:
        return no_update, no_update, "Please enter a username.", no_update, no_update
    user = get_or_create_user(username)
    # Seed semantic memory so the welcome hero can greet by name.
    semantic.set_fact(user["id"], "username", user["username"])
    semantic.set_fact(user["id"], "display_name", user["username"])
    # Record it server-side too, so this path and the SSO one leave the app in the same
    # state. A no-op where there is no server session to write (see core.auth.session).
    auth_session.sign_in(user)
    return ({"id": user["id"], "username": user["username"]}, None, "", *_landing(view))


@callback(
    Output("user-store", "data", allow_duplicate=True),
    Output("active-tab", "data", allow_duplicate=True),
    Output("qs-view", "data", allow_duplicate=True),
    Input("va-url", "pathname"),
    State("user-store", "data"),
    State("qs-view", "data"),
    prevent_initial_call="initial_duplicate",
)
def adopt_server_session(
    _pathname: str, store: dict[str, Any] | None, view: dict[str, Any] | None
) -> Any:
    """Sign the page in from the server's session, when there is one.

    This is how a completed SSO round trip becomes a signed-in app: ``/auth/callback``
    writes the Flask session and redirects to ``/``, and the page that loads has an
    empty browser store. Without this the user would land back on the sign-in card
    having just signed in.

    It also survives a refresh in a new tab, where session storage is empty but the
    cookie is not — the server session is the authority, the store is its copy.
    """
    if _current_user(store)[0] is not None:
        return no_update, no_update, no_update
    user = auth_session.current_user()
    if not user:
        return no_update, no_update, no_update
    return ({"id": user["id"], "username": user["username"]}, *_landing(view))


@callback(
    Output("user-store", "data", allow_duplicate=True),
    Output("active-conversation", "data", allow_duplicate=True),
    Output("va-url", "href"),
    Input("logout-btn", "n_clicks"),
    prevent_initial_call=True,
)
def handle_logout(n_clicks: int) -> tuple[Any, Any, Any]:
    """Sign out of the app, and — under SSO — out of the identity provider too.

    Clearing only the browser store is the bug people file as "logout does not log me
    out": the server session would still be live, and the very next render would adopt
    it straight back. So the session goes first, and where an IdP is configured the
    browser is then sent to ``/auth/logout`` to end the session at the provider as well.
    """
    if not n_clicks:
        return no_update, no_update, no_update
    auth_session.sign_out()
    return None, None, (LOGOUT_PATH if sso_enabled() else no_update)


# 1. -------------------------- SIDEBAR: LIST / NEW / OPEN / DELETE ---------------------------------------


@callback(
    Output("conversation-list", "children"),
    Input("chat-store", "data"),
    Input("active-conversation", "data"),
    Input("chat-mode", "data"),
    State("user-store", "data"),
    prevent_initial_call=True,
)
def refresh_sidebar(
    chat_history: dict[str, Any],
    active_id: str | None,
    mode: str | None,
    user_store: dict[str, Any],
) -> Any:
    """Re-render the conversation list after a turn commits / open / delete / tab.

    Lists only the chats held in the active Chat | Analyst tab. Fires on every
    store change, so it compares first: an unchanged list and highlight is
    `no_update`, which spares the browser a sidebar re-render on every
    poll-driven store update.
    """
    user_id, _ = _current_user(user_store)
    if user_id is None:
        return no_update
    conversations = conversations_in_mode(list_conversations(user_id), mode)
    signature = (
        mode,
        active_id,
        tuple((c["id"], c["title"], c["pinned"]) for c in conversations),
    )
    if _SIDEBAR_SIGNATURE.get(user_id) == signature and ctx.triggered_id == "chat-store":
        return no_update
    _SIDEBAR_SIGNATURE[user_id] = signature
    return conversation_list_children(conversations, active_id)


#: The last sidebar each user was sent: (mode, active id, (id, title, pinned) rows).
_SIDEBAR_SIGNATURE: dict = {}


@callback(
    Output("chat-store", "data", allow_duplicate=True),
    Output("active-conversation", "data", allow_duplicate=True),
    Output("chat-box", "children", allow_duplicate=True),
    Input("new-chat-btn", "n_clicks"),
    State("user-store", "data"),
    prevent_initial_call=True,
)
def start_new_chat(n_clicks: int, user_store: dict[str, Any]) -> tuple[Any, Any, Any]:
    """Reset to a fresh, empty conversation with the welcome hero."""
    if not n_clicks:
        return no_update, no_update, no_update
    user_id, username = _current_user(user_store)
    return {}, None, no_update


@callback(
    Output("conversation-load", "data"),
    Input("chat-cursor", "data"),
    State("user-store", "data"),
    prevent_initial_call=True,
)
def open_conversation(cursor: dict | None, user_store: dict | None) -> Any:
    """Return a scoped load response; the browser discards obsolete selections."""
    if not cursor or not cursor.get("loading"):
        return no_update
    user_id, _ = _current_user(user_store)
    conv_id = cursor.get("thread_id")
    if user_id is None or not conv_id:
        return no_update
    stored = load_conversation(user_id, conv_id)
    if stored is None:
        stored = {"thread_id": conv_id, "messages": []}
    stored = enrich_chat_store(stored)
    job = get_job(conv_id)
    running = bool(job and not job.done and not job.deleted)
    if stored.get("_running") and not running:
        if job and job.done and job.transcript:
            stored = job.transcript
        else:
            stored["_running"] = False
            stored.setdefault("messages", []).append({"type": "AIMessage",
                "content": "This run was interrupted by a server restart. Please send the question again."})
            save_chat_edit(user_id, conv_id, stored, recovering=True)
    return dict(cursor, transcript=stored, running=running)


@callback(
    Output("conversation-list", "children", allow_duplicate=True),
    Output("chat-store", "data", allow_duplicate=True),
    Output("active-conversation", "data", allow_duplicate=True),
    Output("chat-box", "children", allow_duplicate=True),
    Input({"type": "conv-del", "id": ALL}, "n_clicks"),
    State("user-store", "data"),
    State("active-conversation", "data"),
    State("chat-mode", "data"),
    prevent_initial_call=True,
)
def delete_conversation_cb(
    n_clicks_list: list[int | None],
    user_store: dict[str, Any],
    active_id: str | None,
    mode: str | None,
) -> tuple[Any, Any, Any, Any]:
    """Delete a chat; if it was the open one, fall back to a fresh hero."""
    triggered = ctx.triggered_id
    triggered_value = ctx.triggered[0]["value"] if ctx.triggered else None
    if not isinstance(triggered, dict) or not triggered_value:
        return no_update, no_update, no_update, no_update
    conv_id = triggered.get("id")
    user_id, username = _current_user(user_store)
    if user_id is None or not conv_id:
        return no_update, no_update, no_update, no_update

    discard_job(conv_id, partial(delete_conversation, user_id, conv_id))
    items = conversation_list_children(
        conversations_in_mode(list_conversations(user_id), mode), active_id
    )

    if conv_id == active_id:
        return items, {}, None, no_update
    return items, no_update, no_update, no_update


@callback(
    Output("conversation-list", "children", allow_duplicate=True),
    Input({"type": "conv-pin", "id": ALL}, "n_clicks"),
    State("user-store", "data"),
    State("active-conversation", "data"),
    State("chat-mode", "data"),
    prevent_initial_call=True,
)
def toggle_pin_cb(
    n_clicks_list: list[int | None],
    user_store: dict[str, Any],
    active_id: str | None,
    mode: str | None,
) -> Any:
    """Pin or unpin a chat from its row menu, then redraw the grouped list."""
    triggered = ctx.triggered_id
    triggered_value = ctx.triggered[0]["value"] if ctx.triggered else None
    if not isinstance(triggered, dict) or not triggered_value:
        return no_update
    user_id, _ = _current_user(user_store)
    conv_id = triggered.get("id")
    if user_id is None or not conv_id or not toggle_conversation_pin(user_id, conv_id):
        return no_update
    return conversation_list_children(
        conversations_in_mode(list_conversations(user_id), mode), active_id
    )


# Rail collapse used to live here, chat-only and clientside. It is app-wide now —
# every workspace's rail shares one width — so it moved to ``ui.shell.collapse``.


# 2. -------------------------- TRIGGER WOKFLOW + CHAT-STORE UPDATION ---------------------------------------


# --------- helper function ----------------------
def _update_messages(chat_history: dict[str, Any], messages: list[Any]) -> list[Any]:
    """Update the messages list with Rephrased/Original Query"""

    for msg in chat_history.get("messages", {}):
        if msg["type"] == "HumanMessage":
            (
                messages.append(HumanMessage(content=msg["rephrased_content"]))
                if msg.get("rephrased_content")
                else messages.append(HumanMessage(content=msg["content"]))
            )

    return messages


def _update_last_chat_message(
    chat_history: dict[str, Any], user_input: list[str], rephrased_query: str
) -> dict[str, Any]:
    """Update the last chat history message with rephrased query for next turn use"""
    for i in range(len(chat_history["messages"]) - 1, -1, -1):
        if chat_history["messages"][i]["type"] == "HumanMessage":
            chat_history["messages"][i] = {
                "type": "HumanMessage",
                "content": user_input,
                "rephrased_content": rephrased_query,
            }
            break

    return chat_history


def _evidence_specs(state: dict[str, Any], table: str) -> list[dict[str, Any]]:
    """Every result set this turn should show, in reading order.

    One entry per lens (or per analyst chart), each carrying its rows, its chart
    spec and the lens it came from. They become the VIEWS of a single panel
    rather than a chart block each — see :mod:`ui.evidence`.
    """
    analyst_charts = state.get("analyst_charts") or []
    if analyst_charts:
        return [
            {
                "rows": chart.get("rows"),
                # A view with no chart spec is a TABLE view — `ui.evidence`
                # renders its rows directly. That is how the positioning table
                # reaches the panel alongside the charts.
                "chart_data": normalize_chart_spec(chart.get("chart_data"))
                if chart.get("chart_data") else {},
                "lens": chart.get("lens") or "",
                "tab": chart.get("tab") or "",
                "title": chart.get("title") or "",
                "note": chart.get("note") or "",
                # A result set that knows how its columns should read says so,
                # and the panel formats and sorts them accordingly rather than
                # guessing from the cells (see `ui.components.evidence`).
                "column_kinds": chart.get("column_kinds") or {},
                "unit": chart.get("unit") or "",
            }
            for chart in analyst_charts
        ]

    # lens -> (rows field, chart field, flow, analytics-provenance field). The
    # last of these is what lets a tool-path table format itself: the digest
    # records what each computed column IS, so a premium renders as "$1.77M"
    # rather than as the raw "1770.0" the fold left in the cell.
    lenses = {
        "survey": [("survey", "survey_query_result", "survey_chart", "survey", "survey_analytics")],
        "premium": [("premium", "gpr_query_result", "gpr_chart", "gpr", "gpr_analytics")],
        "both": [
            ("premium", "gpr_query_result", "gpr_chart", "gpr", "gpr_analytics"),
            ("survey", "survey_query_result", "survey_chart", "survey", "survey_analytics"),
        ],
    }.get(table, [])

    specs = []
    for lens, rows_key, chart_key, flow, analytics_key in lenses:
        rows = state.get(rows_key)
        if isinstance(rows, list) and rows:
            specs.append(
                {
                    "rows": rows,
                    "chart_data": normalize_chart_spec(state.get(chart_key)),
                    "lens": lens,
                    "column_kinds": kinds_from_digest(
                        flow, (state.get(analytics_key) or {}).get("facts") or []
                    ),
                }
            )
    return specs


def _append_evidence_message(
    chat_history: dict[str, Any], state: dict[str, Any], table: str
) -> None:
    """Append the turn's evidence as ONE message, when it produced any."""
    specs = _evidence_specs(state, table)
    if specs:
        chat_history["messages"].append({"type": "Evidence", "views": specs})


def _collect_dashboard_charts(
    updated_state: dict[str, Any], table: str
) -> list[dict[str, Any]]:
    """The turn's chart specs, for the Boardroom card to lay out inside itself.

    The same evidence the chat panel shows, narrowed to the specs that can
    actually draw — a board slots figures into chart widgets, so a result set
    with no chart has nowhere to go there. One lens map, read by both surfaces.
    """
    return [
        spec
        for spec in _evidence_specs(updated_state, table)
        if spec.get("rows") and (spec.get("chart_data") or {}).get("chart_type")
    ]


def _update_chat_history(
    chat_history: dict[str, Any], updated_state: dict[str, Any], table: str
) -> dict[str, Any]:
    """Update the Chat History as per the query route"""

    # Boardroom Mode: the terminal boardroom_node distilled the answer into a
    # structured digest. Render the whole turn as a single inline dashboard card
    # (KPIs + commentary + charts) instead of plain commentary + chart blocks.
    # Gate on `boardroom_mode` too: the persistent checkpointer can carry a stale
    # digest from a previous turn, so only honour it when this turn ran in mode.
    boardroom = updated_state.get("boardroom") if updated_state.get("boardroom_mode") else None
    if boardroom:
        charts = _collect_dashboard_charts(updated_state, table)
        # Build the editable document ONCE and persist it on the message, so user
        # edits (values, layout, added widgets/pages) survive re-renders and save
        # with the conversation.
        doc = build_boardroom_document(boardroom, len(charts))
        chat_history["messages"].append(
            {
                "type": "Boardroom",
                "digest": boardroom,
                "doc": doc,
                "charts": charts,
            }
        )
        return chat_history

    # The analyst agent selects one primary chart with its own rows.
    # When present, render it instead of the per-flow chart that
    # the deterministic rails attach.
    logger.info(
        "update_chat_history: table=%r analyst_charts=%d",
        table,
        len(updated_state.get("analyst_charts") or []),
    )

    if table == "survey":

        if updated_state.get("survey_overflow", False):
            dataOverflowMsg = updated_state.get("survey_data_overflow_msg", None)
            chat_history["messages"].append(
                {
                    "type": "DataOverflow",
                    "content": dataOverflowMsg,
                    "has_data_overflow": True,
                    "query_result": updated_state["survey_query_result"],
                }
            )

        else:
            survey_response = updated_state.get("survey_response", "")

            chat_history["messages"].append(
                {
                    "type": "AIMessage",
                    "content": survey_response.strip(),
                    "has_data_overflow": False,
                }
            )
            _append_evidence_message(chat_history, updated_state, table)

    elif table == "premium":
        gpr_response = updated_state.get("gpr_response", "")

        chat_history["messages"].append(
            {
                "type": "AIMessage",
                "content": gpr_response.strip(),
                "has_data_overflow": False,
            }
        )

        _append_evidence_message(chat_history, updated_state, table)

        gimmi_response = updated_state.get("gimmi_response", "")
        if gimmi_response:
            chat_history["messages"].append(
                {
                    "type": "AIMessage",
                    "content": gimmi_response.strip(),
                    "has_data_overflow": False,
                }
            )

    elif table == "both":
        combined = updated_state.get("combined_response") or ""
        legacy = updated_state.get("combined_result")
        if not combined and isinstance(legacy, str):
            combined = legacy
        chat_history["messages"].append(
            {
                "type": "AIMessage",
                "content": (combined or "").strip(),
                "has_data_overflow": False,
            }
        )

        # Both lenses become two VIEWS of one panel, not two chart blocks.
        _append_evidence_message(chat_history, updated_state, table)

    elif table == "fallback":
        fallback = updated_state.get("out_of_scope_answer", None)
        chat_history["messages"].append(
            {
                "type": "AIMessage",
                "content": fallback.strip(),
                "has_data_overflow": False,
            }
        )

    return chat_history


def _stamp_answer_context(
    chat_history: dict[str, Any],
    state: dict[str, Any],
    question: str | None,
    first_new: int,
    scope: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Record on each of this turn's answers what its action row needs to know.

    The footer under an answer offers the next step (explore drivers, export,
    raise a decision, rebuild as a board), and each of those needs the turn it
    came from — the question, the route, whether any rows were returned, and the
    shape the answer was written in. Stamped once here, while the turn's state is
    still in hand, rather than re-derived per click from a transcript that no
    longer knows which message belonged to which turn.

    `first_new` is the message count from BEFORE this turn appended, so only its
    own answers are stamped. Testing for a missing field instead would also catch
    every answer in a conversation saved before this existed, and label each of
    them with the current turn's question.
    """
    context = {
        "question": question or "",
        "route": state.get("current_route") or "",
        "shape": answer_shape(state.get("routing_context")),
        # When this answer was written. Recorded here, at commit, because the
        # renderer runs again on every store change and would otherwise stamp
        # each answer with the time it was last looked at.
        "ts": now_stamp(),
        # Provenance is built HERE because the graph state — the queries, their
        # rows — is in hand at commit and gone afterwards. Per answer, because
        # each one is checked against the evidence for its own prose.
        # The scope is stamped per answer, not held once for the conversation,
        # because the answer states its own filters and an older answer must keep
        # stating the scope IT was built from.
        "scope": list(scope or []),
    }
    messages = chat_history.get("messages", [])
    for idx, message in enumerate(messages):
        if idx < first_new or message.get("type") != "AIMessage":
            continue
        message.update(context)
        # What this answer cost to produce — time, model calls, tokens. Stamped
        # here, like the timestamp, because the meter is gone after commit.
        if state.get("_run"):
            message["run"] = state["_run"]
        message["provenance"] = answer_provenance.build(
            state, message.get("content") or "", question=question or ""
        ).as_dict()
        # Asked of the transcript, not of the graph state: `_rows_for_answer` is
        # what the Export action will actually read, so deriving the flag from
        # anywhere else risks offering a download that then finds nothing.
        message["has_rows"] = bool(_rows_for_answer(chat_history, idx))
    return chat_history


def _commit_turn(
    chat_history: dict[str, Any], state: dict[str, Any]
) -> dict[str, Any]:
    """Fold a completed (non-interrupted) turn's final state into the transcript."""
    rephrased_query = state.get("rephrased_user_query")
    table = state.get("current_route")
    last_human = next(
        (
            m.get("content")
            for m in reversed(chat_history.get("messages", []))
            if m.get("type") == "HumanMessage"
        ),
        None,
    )
    if last_human is not None:
        chat_history = _update_last_chat_message(chat_history, last_human, rephrased_query)
    first_new = len(chat_history.get("messages", []))
    chat_history = _update_chat_history(chat_history, state, table)
    # The scope this turn actually resolved to. Derived from the same routing
    # context the Boardroom digest uses, so the answer, the board and the
    # exported slide always state the same scope.
    scope = chips_to_dicts(chips_from_state(state, chat_history.get("custom_peers")))
    chat_history = _stamp_answer_context(
        chat_history, state, last_human, first_new, scope
    )
    chat_history["followups"] = state.get("followup_questions") or []
    return chat_history


def _run_graph_turn(request: TurnRequest, job: Job) -> None:
    """Run the graph; the job registry calls finalization even after an error.

    Two handlers ride on the turn's config: the token stream (live draft + Stop)
    and the usage meter, which sees every model call the turn makes — including
    the direct invokes that never reported their own tokens.
    """
    recorder = RunRecorder()
    job.recorder = recorder
    handlers = [TokenStreamHandler(job.cancel, job.append_partial),
                UsageCallbackHandler(recorder)]
    status = "ok"
    try:
        for event in langgraph.stream_workflow(
            request.input_obj, thread_id=request.thread_id, cancel=job.cancel, callbacks=handlers
        ):
            if "interrupt" in event:
                job.interrupt = event["interrupt"] or {}
                status = "clarify"
            elif "node" in event:
                job.progress = advance_progress(job.progress, event["node"])
                step = step_for(event["node"])
                if step is not None:
                    recorder.enter(event["node"], step.label)
                if event["node"] in ANSWER_READY_NODES and job.early_transcript is None:
                    _publish_answer_early(request, job)
    except JobCancelled:
        job.cancelled = True
        job.trace = recorder.finish("cancelled")
        return
    except Exception:
        job.trace = recorder.finish("error")
        raise
    job.cancelled = job.cancel.is_set()
    job.trace = recorder.finish("cancelled" if job.cancelled else status)
    if not job.cancelled:
        job.state = dict(langgraph.get_state_values(request.thread_id), _run=job.trace)


#: Nodes that run only AFTER the answer is written. When one starts, the answer
#: is already in the checkpoint and can be shown while the tail finishes.
ANSWER_READY_NODES = frozenset({"followup_node"})


def _publish_answer_early(request: TurnRequest, job: Job) -> None:
    """Show the answer now; follow-ups and the board arrive with the final save.

    Board turns are skipped: their answer IS the board, built by the last node.
    Best effort — a failure here only means the reader waits for the final
    transcript, exactly as before.
    """
    try:
        state = langgraph.get_state_values(request.thread_id)
        if state.get("boardroom_mode"):
            return
        job.early_transcript = provisional_transcript(request, job, state, _commit_turn)
    except Exception:  # noqa: BLE001 - never cost the turn
        logger.exception("Early answer publish failed for %s", request.thread_id)


def _launch_job(thread_id: str, input_obj: Any, chat_history: dict,
                user_id: int | str | None) -> Job:
    request = TurnRequest(thread_id, user_id, deepcopy(chat_history), input_obj)
    return start_job(thread_id, partial(_run_graph_turn, request), user_id=user_id,
                     prepare=partial(_prepare_turn, request),
                     finalize=partial(_finish_job, request))


def _prepare_turn(request: TurnRequest, job: Job) -> None:
    """Persist pending state only after the registry accepts this turn."""
    if request.user_id is not None:
        pending = dict(request.transcript, _running=True, _job_id=job.id)
        save_conversation(request.user_id, request.thread_id, pending)


def _launch_chat_mode_job(thread_id: str, chat_history: dict, user_id: int | str | None,
                          *, resume_answer: str | None = None) -> Job:
    """Start a Chat mode turn: the same job, save and meter plumbing as Analyst."""
    request = TurnRequest(thread_id, user_id, deepcopy(chat_history), None)
    worker = partial(run_chat_mode_turn, request, deps_factory=chat_deps_factory,
                     resume_answer=resume_answer)
    return start_job(thread_id, worker, user_id=user_id,
                     prepare=partial(_prepare_turn, request),
                     finalize=partial(_finish_job, request, commit=commit_chat_mode_turn))


def _finish_job(request: TurnRequest, job: Job, *, commit=None) -> None:
    finalize_turn(request, job, commit=commit or _commit_turn, persist=save_conversation)
    _save_turn_trace(request, job)
    _record_turn_usage(request, job)
    if request.user_id is None or job.error or job.cancelled or job.interrupt is not None:
        return
    question = next((m.get("content") for m in reversed(job.transcript.get("messages", []))
                     if m.get("type") == "HumanMessage"), None)
    # The scope the answer RESOLVED to, read off its stamped chips — the memory
    # layer (core.memory.focus) remembers what the user works on from this.
    answered = next((m for m in reversed(job.transcript.get("messages", []))
                     if m.get("type") == "AIMessage"), {})
    if question:
        try:
            episodic_store.record_question(request.user_id, request.thread_id, question,
                                           job.state.get("current_route"),
                                           scope=scope_from_chips(answered.get("scope") or []))
            invalidate_suggestions(request.user_id)
        except Exception:
            logger.exception("Could not record memory for completed job %s", job.id)


def _record_turn_usage(request: TurnRequest, job: Job) -> None:
    """Add this turn's question and reply to the user's usage workbook."""
    if request.user_id is None or job.cancelled:
        return
    messages = (job.transcript or {}).get("messages") or request.transcript.get("messages", [])
    try:
        question, reply = last_question_and_reply(messages)
    except Exception:  # noqa: BLE001 - usage logging never costs the turn
        logger.exception("Could not read the turn for usage metrics (%s)", job.id)
        return
    if not question:
        return
    if job.error:
        status, reply = "error", str(job.error)
    elif job.interrupt is not None:
        status = "clarification"
    else:
        status = "ok"
    event = chat_turn_event(
        question,
        reply,
        status=status,
        thread_id=request.thread_id,
        route=(job.state or {}).get("current_route") or "",
    )
    record_usage(actor_for_app_user(request.user_id), event)


def _save_turn_trace(request: TurnRequest, job: Job) -> None:
    """Append this turn's meter reading to the observability ledger."""
    trace = job.trace or {}
    if not trace:
        return
    if job.error:
        trace = dict(trace, status="error")
    # The id stamped on this turn's answer (`stamp_turn_id`), so feedback joins it.
    trace = dict(trace, turn_id=job.id)
    question = next((m.get("content") for m in reversed(request.transcript.get("messages", []))
                     if m.get("type") == "HumanMessage"), "")
    state = job.state or {}
    save_trace(request.user_id, request.thread_id, trace, question=question or "",
               route=state.get("current_route") or "",
               shape=answer_shape(state.get("routing_context")) if state else "")


@callback(
    Output("trigger-gpt", "data", allow_duplicate=True),
    Output("job-poll", "disabled", allow_duplicate=True),
    Output("thinking-agent", "children", allow_duplicate=True),
    Input("trigger-gpt", "data"),
    State("chat-store", "data"),
    State("user-store", "data"),
    State("boardroom-mode-store", "data"),
    prevent_initial_call=True,
)
def launch_new_job(
    is_trigger: bool,
    chat_history: dict[str, Any],
    user_store: dict[str, Any],
    boardroom_mode: bool,
) -> tuple[bool, bool | NoUpdate, str | NoUpdate]:
    """Kick off a streaming run for a new user turn (non-blocking)."""
    if not is_trigger:
        return False, no_update, no_update

    chat_history = chat_history or {}
    thread_id = chat_history.get("thread_id") or uuid.uuid4().hex[:12]
    user_id, _ = _current_user(user_store)
    user_input = [
        msg for msg in chat_history["messages"] if msg["type"] == "HumanMessage"
    ][-1]["content"]

    if chat_history.get("mode") == "chat":
        _launch_chat_mode_job(thread_id, chat_history, user_id)
        return False, False, "Starting…"

    custom_peers = chat_history.get("custom_peers") or None
    from core.state.turn import fresh_turn_outputs
    state_obj = AgentState(
        messages=[HumanMessage(content=user_input)],
        user_id=str(user_id) if user_id is not None else None,
        # Threaded through so the conversation meta-intent handler can load the
        # full saved transcript (both sides) for "summarize our discussion".
        thread_id=thread_id,
        custom_peers=custom_peers,
        custom_peers_active=bool(custom_peers and custom_peers.get("peers")),
        boardroom_mode=bool(boardroom_mode),
        **fresh_turn_outputs(),
    )
    _launch_job(thread_id, state_obj, chat_history, user_id)
    return False, False, "Starting…"


@callback(
    Output("trigger-resume", "data", allow_duplicate=True),
    Output("job-poll", "disabled", allow_duplicate=True),
    Output("thinking-agent", "children", allow_duplicate=True),
    Input("trigger-resume", "data"),
    State("chat-store", "data"),
    State("user-store", "data"),
    prevent_initial_call=True,
)
def launch_resume_job(
    is_trigger: bool, chat_history: dict[str, Any], user_store: dict | None = None
) -> tuple[bool, bool | NoUpdate, str | NoUpdate]:
    """Kick off a streaming resume after the user answers a clarify card."""
    if not is_trigger:
        return False, no_update, no_update

    chat_history = chat_history or {}
    answer = chat_history.get("pending_clarification_answer")
    thread_id = chat_history.get("thread_id")
    if not answer or not thread_id:
        return False, no_update, no_update

    user_id, _ = _current_user(user_store)
    if chat_history.get("mode") == "chat":
        _launch_chat_mode_job(thread_id, chat_history, user_id, resume_answer=resume_answer_of(answer))
        return False, False, "Resuming…"
    _launch_job(thread_id, Command(resume=answer), chat_history, user_id)
    return False, False, "Resuming…"




def _fmt_elapsed(seconds: int) -> str:
    """Elapsed time with its units spelled out: ``42s``, then ``1m 05s``.

    A bare ``1:05`` reads as a timestamp; on a status line the units say what
    the number is without the user having to work it out.
    """
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m {secs:02d}s"


@callback(
    Output("job-event", "data"),
    Input("job-poll", "n_intervals"),
    State("chat-cursor", "data"),
    State("user-store", "data"),
    prevent_initial_call=True,
)
def poll_job(n_intervals: int, cursor: dict | None, user_store: dict | None) -> Any:
    """Read a compact cursor. Persisted transcripts are sent once at completion."""
    cursor = cursor or {}
    if cursor.get("loading"):
        return no_update
    job = get_job(cursor.get("thread_id"))
    user_id, _ = _current_user(user_store)
    event = {"selection_id": cursor.get("selection_id"), "thread_id": cursor.get("thread_id")}
    if job is None or job.deleted or str(job.user_id) != str(user_id):
        return dict(event, done=True, status="", transcript=None)
    if job.done and cursor.get("job_id") == job.id:
        return dict(event, done=True, status="", transcript=None)
    if job.done:
        return dict(event, done=True, status=job.error or "", transcript=job.transcript or None)
    early = job.early_transcript
    if early is not None and cursor.get("job_id") == early.get("_job_id"):
        early = None  # this browser already shows it; send it once, not every tick
    return dict(event, done=False, status=label_of(job.progress),
                elapsed=_fmt_elapsed(job.elapsed_seconds()), transcript=early)




@callback(
    Output("persist-sink", "data"),
    Input("chat-store", "data"),
    State("user-store", "data"),
    State("is-thinking", "data"),
    prevent_initial_call=True,
)
def persist_chat_edits(
    chat_history: dict[str, Any], user_store: dict[str, Any], is_thinking: bool
) -> NoUpdate:
    """Persist out-of-turn edits to the transcript (e.g. Boardroom widget tweaks).

    Boardroom edit callbacks mutate the ``doc`` inside ``chat-store`` but never run
    a graph turn, so without this the changes only live in the in-memory store and
    vanish on reopen. The worker owns persistence while a turn is running;
    stale edits cannot overwrite that job's completed transcript.
    """
    if is_thinking:
        return no_update
    user_id, _ = _current_user(user_store)
    thread_id = (chat_history or {}).get("thread_id")
    if user_id is None or not thread_id:
        return no_update
    job = get_job(thread_id)
    if job is None or job.done:
        save_chat_edit(user_id, thread_id, chat_history)
    return no_update


@callback(
    Output("thinking-agent", "children", allow_duplicate=True),
    Input("stop-btn", "n_clicks"),
    State("chat-store", "data"),
    prevent_initial_call=True,
)
def stop_job(n_clicks: int, chat_history: dict[str, Any]) -> str | NoUpdate:
    """Cooperatively cancel the in-flight run; the poll loop finalizes the rest."""
    if not n_clicks:
        return no_update
    cancel_job((chat_history or {}).get("thread_id"))
    return "Stopping…"


@callback(
    Output("usage-modal", "is_open"),
    Output("usage-body", "children"),
    Input("menu-usage", "n_clicks"),
    State("user-store", "data"),
    prevent_initial_call=True,
)
def open_usage(n_clicks: int, user_store: dict | None) -> tuple[Any, Any]:
    """Tools -> Usage & speed: the user's answer times and token use."""
    if not n_clicks:
        return no_update, no_update
    user_id, _ = _current_user(user_store)
    return True, usage_body(usage_summary(user_id), recent_traces(user_id, 10))


# 3. -------------------------- RENDER CHAT ---------------------------------------


def enrich_chat_store(chat_history: dict[str, Any], user_store: dict[str, Any] | None = None) -> Any:
    """Hydrate legacy board documents at load time, without an async store writer."""
    chat = deepcopy(chat_history or {})
    for message in chat.get("messages") or []:
        if message.get("type") == "Boardroom" and not message.get("doc"):
            message["doc"] = build_boardroom_document(message.get("digest") or {}, len(message.get("charts") or []))
    return chat


def _evidence_after(messages: list[dict[str, Any]], idx: int) -> tuple[list[dict[str, Any]], set]:
    """The evidence specs belonging to the answer at `idx`, and their indices.

    An answer and its chart/table are one card, so the renderer has to know which
    messages the answer owns. They are the ones between it and the next message
    that starts a new turn — the same rule `_rows_for_answer` uses, kept in step
    deliberately so the card and the Export action can never disagree about what
    an answer's evidence is.
    """
    specs: list[dict[str, Any]] = []
    consumed: set = set()
    for offset, message in enumerate(messages[idx + 1:], start=idx + 1):
        kind = message.get("type")
        if kind in ("HumanMessage", "AIMessage", "Boardroom", "ClarifyCard"):
            break
        if kind in ("Evidence", "SQLOutputForCharts"):
            specs.extend(
                message.get("views")
                or [{"rows": message.get("updated_query"),
                     "chart_data": message.get("chart_data")}]
            )
            consumed.add(offset)
    return specs, consumed


@callback(
    Output("chat-render", "data"),
    Input("chat-store", "data"),
    # Progress ticks must not rebuild the transcript or its Plotly charts.
    State("is-thinking", "data"),
    Input("boardroom-edit-mode", "data"),
    Input("answer-editing", "data"),
    State("boardroom-active-page", "data"),
    State("user-store", "data"),
    Input("chat-cursor", "data"),
    prevent_initial_call=True,
)
def render_chat_event(chat_history, is_thinking, edit_mode, editing_idx, active_pages, user, cursor):
    cursor = cursor or {}
    if cursor.get("loading") or cursor.get("thread_id") != (chat_history or {}).get("thread_id"):
        return no_update
    children = render_chat(chat_history, is_thinking, edit_mode, editing_idx, active_pages, user)
    if children is no_update:
        return no_update
    return dict(cursor, children=children)


def render_chat(
    chat_history: dict[str, Any],
    is_thinking: bool,
    edit_mode: bool,
    editing_idx: Any,
    active_pages: dict[str, Any],
    user: dict[str, Any] | None,
) -> list[Any] | NoUpdate:

    chat_items: list[Any] = []
    chart_idx = 0  # unique, stable per-chart id for the Chart/Data toggle
    initial = ((user or {}).get("username") or "")
    # Where next, offered ONCE: on the newest answer's card, at its foot. They
    # used to be split between the card and a separate block under it, which made
    # one list of suggestions read as two unrelated features (`next_questions`).
    messages_all = (chat_history or {}).get("messages") or []
    last_answer = max(
        (i for i, m in enumerate(messages_all) if m.get("type") == "AIMessage"),
        default=-1,
    )
    pending_followups = list((chat_history or {}).get("followups") or [])
    if is_thinking:  # the next turn is already running; do not offer another
        pending_followups = []
    absorbed: set = set()  # evidence messages already drawn inside their answer
    # The conversation's running cost, shown in the newest answer's meter.
    chat_usage = conversation_usage(messages_all)

    # Guard on messages presence: chat-store can hold side state (e.g. custom_peers)
    # before any turn exists. Returning [] then would wipe the welcome hero, so only
    # re-render once there is an actual transcript.
    if chat_history and chat_history.get("messages"):
        messages = chat_history["messages"]
        for msg_idx, msg in enumerate(messages):
            if msg_idx in absorbed:
                continue

            if msg["type"] == "Boardroom":
                # The editable document is built + stored at commit time; rebuild it
                # for legacy messages that predate the builder.
                specs = msg.get("charts") or []
                doc = msg.get("doc") or build_boardroom_document(
                    msg.get("digest") or {}, len(specs)
                )
                # Figures kept index-aligned with specs (None where unbuildable) so a
                # chart widget's spec_index always maps to the right figure. Shared
                # with the PPT export so both views draw identical charts.
                figures = boardroom_figures_for_specs(specs, doc, compact=True)
                active_page = int((active_pages or {}).get(str(msg_idx), 0) or 0)
                chat_items.append(
                    render_boardroom_document(
                        doc, figures, edit_mode=bool(edit_mode),
                        card_idx=msg_idx, active_page=active_page,
                    )
                )

            elif msg["type"] in ("Evidence", "SQLOutputForCharts"):
                # One panel per turn, one view per result set. `SQLOutputForCharts`
                # is the pre-panel shape — a conversation saved then holds one
                # message per chart, and each still opens as a single-view panel.
                # Orphaned evidence only: an answer absorbs the evidence that
                # follows it (see `_evidence_after`), so reaching one here means
                # it has no answer to belong to.
                specs = msg.get("views") or [
                    {"rows": msg.get("updated_query"), "chart_data": msg.get("chart_data")}
                ]
                views = build_views(specs)
                if not views:
                    continue
                pane_ids = list(range(chart_idx, chart_idx + len(views)))
                chart_idx += len(views)
                chat_items.append(evidence_panel(views, msg_idx, pane_ids))

            elif msg["type"] == "Contribution":
                # Pre-card shape: a decomposition saved as its own message.
                panel = contribution_panel(msg.get("contribution"))
                if panel is not None:
                    chat_items.append(panel)

            elif msg["type"] == "HumanMessage":
                chat_items.append(
                    user_message(msg["content"], ts=msg.get("ts") or "", initial=initial)
                )

            elif msg["type"] == "AIMessage":
                content = msg.get("content") or ""
                if msg.get("mode") == "chat":
                    chat_items.append(plain_answer(msg))
                    continue

                # Whether to wrap this answer in the consulting-card chrome.
                # The turn's answer shape decides it: a lookup is a plain bubble,
                # anything else is a finding. The markdown heuristic below is the
                # fallback for transcripts saved before the shape was stamped —
                # it reads the old fixed template ("Executive Summary", or two or
                # more H3 sections), which every answer used to produce.
                is_insight = is_finding(
                    msg.get("shape") or "",
                    looks_structured=(
                        "Executive Summary" in content
                        or content.lstrip().startswith("### ")
                        or content.count("### ") >= 2
                    ),
                )

                specs, consumed = _evidence_after(messages, msg_idx)
                absorbed |= consumed
                views = build_views(specs)
                pane_ids = list(range(chart_idx, chart_idx + len(views)))
                chart_idx += len(views)
                chat_items.append(
                    ai_message(
                        content,
                        is_insight,
                        idx=msg_idx,
                        question=msg.get("question") or "",
                        route=msg.get("route") or "",
                        shape=msg.get("shape") or "",
                        has_rows=bool(msg.get("has_rows")),
                        # The peer set has its own editable pill on the composer,
                        # so it is not restated as a read-only chip here.
                        scope=[
                            chip
                            for chip in (msg.get("scope") or [])
                            if chip.get("key") != "peers"
                        ],
                        provenance=msg.get("provenance"),
                        evidence=views,
                        contribution=msg.get("contribution"),
                        card_idx=msg_idx,
                        pane_ids=pane_ids,
                        editing=(editing_idx == msg_idx),
                        ts=msg.get("ts") or "",
                        source=dataset_label(msg.get("provenance")),
                        followups=(
                            pending_followups if msg_idx == last_answer else ()
                        ),
                        run=msg.get("run"),
                        usage=chat_usage if msg_idx == last_answer else None,
                    )
                )

            elif msg["type"] == "ClarifyCard":
                chat_items.append(clarify_card(msg.get("payload") or {}))

            elif msg["type"] == "DataOverflow":
                try:
                    parts = [dcc.Markdown(msg["content"])]
                    chat_items.append(
                        html.Div(parts, className="message overflow-message")
                    )

                    chat_items.append(
                        html.Div([html.Button("Excel Data", id="download-btn")])
                    )

                except Exception:
                    logger.exception("Error rendering the data-overflow message")

        # The live "Running X agent… · Ns" status renders in the dedicated
        # thinking-bar above the input (updated by poll_job), not inline here.
        return chat_items

    return [_welcome_for(user)]


def _welcome_for(user: dict[str, Any] | None) -> Any:
    """The empty state for this user, with what memory knows about them."""
    user_id, username = _current_user(user)
    if user_id is None:
        return welcome_hero(username)
    return welcome_hero(
        username,
        generate_starter_questions(user_id),
        focus=user_focus(user_id),
        conversations=list_conversations(user_id),
    )


# 4. -------------------------- UPDATE CHAT-STORE ---------------------------------------


@callback(
    Output("chat-store", "data"),
    Output("trigger-gpt", "data"),
    Output("is-thinking", "data"),
    Output("user-input", "value"),
    Input("send-btn", "n_clicks"),
    State("user-input", "value"),
    State("chat-store", "data"),
    State("chat-cursor", "data"),
    State("chat-mode", "data"),
    prevent_initial_call=True,
)
def update_chat(
    n_clicks: int,
    user_input: str,
    chat_history: dict[str, Any],
    cursor: dict | None = None,
    mode: str | None = None,
) -> tuple[dict[str, Any], Optional[bool], Optional[bool], Optional[str]]:

    chat_history = chat_history or {}
    if cursor and (cursor.get("loading") or cursor.get("thread_id") != chat_history.get("thread_id")):
        return no_update, no_update, no_update, no_update
    chat_history.setdefault("thread_id", uuid.uuid4().hex[:12])

    running = get_job(chat_history["thread_id"])
    if running is not None and not running.done:
        return no_update, no_update, no_update, no_update

    if not (user_input or "").strip():
        return chat_history, no_update, no_update, no_update

    # A slash command becomes an ordinary question here and takes the normal
    # path — `/brief Zurich` and "brief me on Zurich" cannot drift apart,
    # because after this line they are the same string. The wording of each
    # expansion is what makes its answer shape detect (see
    # `core.answers.commands`), so nothing else has to carry the intent.
    question, _shape = slash_commands.expand(user_input)

    # A conversation keeps the mode it started in (Chat or Analyst).
    if not chat_history.get("messages"):
        chat_history["mode"] = mode or "chat"
    chat_history.setdefault("messages", []).append(
        {
            "type": "HumanMessage",
            "content": question,
            "rephrased_content": None,
            "ts": now_stamp(),
        }
    )
    chat_history["followups"] = []  # drop previous-turn suggestions

    return chat_history, True, True, ""


# 4b. -------------------------- SUGGESTION / FOLLOW-UP CHIP CLICK ---------------------------------------


@callback(
    Output("chat-store", "data", allow_duplicate=True),
    Output("trigger-gpt", "data", allow_duplicate=True),
    Output("is-thinking", "data", allow_duplicate=True),
    Input({"type": "suggestion-chip", "idx": ALL, "q": ALL}, "n_clicks"),
    State("chat-store", "data"),
    State("chat-cursor", "data"),
    prevent_initial_call=True,
)
def ask_suggested_question(
    n_clicks_list: list[int | None], chat_history: dict[str, Any], cursor: dict | None = None
) -> tuple[dict[str, Any] | NoUpdate, Optional[bool], Optional[bool]]:
    """Send a starter or follow-up chip's question as if the user typed it."""

    if cursor and (cursor.get("loading") or cursor.get("thread_id") != (chat_history or {}).get("thread_id")):
        return no_update, no_update, no_update
    running = get_job((chat_history or {}).get("thread_id"))
    if running is not None and not running.done:
        return no_update, no_update, no_update

    triggered = ctx.triggered_id
    triggered_value = ctx.triggered[0]["value"] if ctx.triggered else None

    # Guard against the spurious fire when new chips mount with n_clicks=0/None.
    if not isinstance(triggered, dict) or not triggered_value:
        return no_update, no_update, no_update

    question = (triggered.get("q") or "").strip()
    if not question:
        return no_update, no_update, no_update

    chat_history = chat_history or {}
    chat_history.setdefault("thread_id", uuid.uuid4().hex[:12])
    chat_history.setdefault("messages", []).append(
        {
            "type": "HumanMessage",
            "content": question,
            "rephrased_content": None,
            "ts": now_stamp(),
        }
    )
    chat_history["followups"] = []  # drop previous-turn suggestions

    return chat_history, True, True


# 4b-ii. ------------------------ STARTER CHIP CLICK ---------------------------------------


@callback(
    Output("user-input", "value", allow_duplicate=True),
    Input({"type": "starter-chip", "idx": ALL, "q": ALL}, "n_clicks"),
    prevent_initial_call=True,
)
def load_starter_question(_clicks: list[int | None]) -> str | NoUpdate:
    """Put a starter in the box instead of sending it.

    A starter is an example, and its scope is almost never quite the reader's —
    they want Zurich in the UK, not in Canada. Sending it on click meant the only
    way to fix that was to wait for the wrong answer and retype the question.
    Loading it leaves them one edit from their own, with the cursor already in
    the right place.
    """
    triggered = ctx.triggered_id
    if not isinstance(triggered, dict) or not (ctx.triggered and ctx.triggered[0]["value"]):
        return no_update
    return (triggered.get("q") or "").strip() or no_update


# 4c. -------------------------- HITL CLARIFICATION SUBMIT + RESUME ---------------------------------------


@callback(
    Output("chat-store", "data", allow_duplicate=True),
    Output("trigger-resume", "data", allow_duplicate=True),
    Output("is-thinking", "data", allow_duplicate=True),
    Output("custom-peers-open", "data", allow_duplicate=True),
    Input({"type": "clarify-option", "qid": ALL, "value": ALL}, "n_clicks"),
    Input({"type": "clarify-free-submit", "qid": ALL}, "n_clicks"),
    State({"type": "clarify-free-text", "qid": ALL}, "value"),
    State("chat-store", "data"),
    prevent_initial_call=True,
)
def submit_clarification(
    option_clicks: list[int | None],
    free_clicks: list[int | None],
    free_texts: list[str | None],
    chat_history: dict[str, Any],
) -> tuple[Any, Any, Any, Any]:
    """Record one question's answer; resume once EVERY question is answered.

    The clarify card may carry several questions (unresolved-entity "did you
    mean" MCQs + the LLM ambiguity question). Each click answers ONE question
    (keyed by qid); partial answers re-render the card with the selection
    locked, and the resume worker fires only when the last open question is
    answered — with `{question_id: answer}` for the multi-question gate, or the
    bare string the single-question custom-peer gate expects. Kept deliberately
    fast (no LLM call) so the thinking indicator paints immediately.
    """

    triggered = ctx.triggered_id
    triggered_value = ctx.triggered[0]["value"] if ctx.triggered else None

    # Guard the spurious fire when the card (re)mounts (n_clicks 0/None).
    if not triggered_value or not isinstance(triggered, dict):
        return no_update, no_update, no_update, no_update

    qid = str(triggered.get("qid") or "q0")
    if triggered.get("type") == "clarify-option":
        answer = (triggered.get("value") or "").strip()
    elif triggered.get("type") == "clarify-free-submit":
        # Map this question's typed value out of the aligned pattern states.
        answer = ""
        states = ctx.states_list[0] if ctx.states_list else []
        for entry in states:
            entry_id = entry.get("id") or {}
            if str(entry_id.get("qid")) == qid:
                answer = (entry.get("value") or "").strip()
                break
    else:
        return no_update, no_update, no_update, no_update

    if not answer:
        return no_update, no_update, no_update, no_update

    chat_history = chat_history or {}
    if not chat_history.get("awaiting_clarification"):
        return no_update, no_update, no_update, no_update

    pending_card = next(
        (
            m
            for m in reversed(chat_history.get("messages", []))
            if m.get("type") == "ClarifyCard"
        ),
        None,
    )
    if pending_card is None:
        return no_update, no_update, no_update, no_update
    payload = dict(pending_card.get("payload") or {})

    # "Pick new peers" on the carrier-mismatch card opens the Custom Peers dialog
    # instead of resuming; the thread stays paused until apply_custom_peers resumes
    # it with the freshly chosen set. Leave the card + awaiting flag intact.
    if payload.get("kind") == "custom_peer_mismatch" and answer == "Pick new peers":
        return no_update, no_update, no_update, True

    questions = clarify_questions_of(payload)
    answers = dict(payload.get("answers") or {})
    answers[qid] = answer
    open_qids = [
        q_id
        for q in questions
        if (q_id := str(q.get("id") or "q0")) not in answers
    ]

    if open_qids:
        # Partial: lock this question's selection and keep the card up.
        payload["answers"] = answers
        pending_card["payload"] = payload
        return chat_history, no_update, no_update, no_update

    # Complete: drop the card; record the answers as one readable user turn.
    summary = "; ".join(
        clarify_answer_label(answers[q_id])
        for q in questions
        if (q_id := str(q.get("id") or "q0")) in answers
    )
    chat_history["messages"] = [
        m for m in chat_history.get("messages", []) if m.get("type") != "ClarifyCard"
    ]
    chat_history["messages"].append(
        {"type": "HumanMessage", "content": summary, "rephrased_content": None}
    )
    # Resume value: the clarify gate takes {qid: answer}; the single-question
    # custom-peer gate (flat legacy payload, no "questions" key) takes a string.
    if "questions" in payload:
        resume_value: Any = answers
    else:
        resume_value = answer
    # Hand the answers to the resume worker; keep awaiting_clarification True
    # until the resume actually completes so a stray click can't double-resume.
    chat_history["pending_clarification_answer"] = resume_value
    chat_history["followups"] = []

    return chat_history, True, True, no_update


# 5. -------------------------- DOWNLOAD BTN FOR ADDITIONAL DATA ---------------------------------------


@callback(
    Output("download-excel", "data"),
    Input("download-btn", "n_clicks", allow_optional=True),
    Input("chat-store", "data"),
    State("chat-box", "children"),
    prevent_initial_call=True,
)
def download_data(n_clicks, chat_history, chat_messages):
    if chat_history:
        try:
            for msg in chat_history["messages"]:
                if msg["type"] == "DataOverflow":

                    triggered = ctx.triggered_id

                    if (triggered == "download-btn") and (n_clicks):
                        data = msg["query_result"]

                        df = pd.DataFrame(data)
                        return dcc.send_data_frame(
                            df.to_excel, "query_data.xlsx", index=False
                        )

                else:
                    continue

        except Exception:
            logger.exception("Error while downloading data")
            return None

    return no_update


def _answer_at(chat_history: dict[str, Any], idx: Any) -> dict[str, Any]:
    """The answer message at `idx`, or an empty dict when the index is stale."""
    messages = (chat_history or {}).get("messages", [])
    if isinstance(idx, int) and 0 <= idx < len(messages):
        return messages[idx] or {}
    return {}


# 6. -------------------------- THUMBS UP/DOWN FEEDBACK ---------------------------------------


# Instant visual confirmation: mark the clicked thumb active (clientside, no
# round-trip). The server callback below records it to episodic memory.
clientside_callback(
    """
    function(up, down) {
        const ctx = window.dash_clientside.callback_context;
        const trig = ctx.triggered.length ? ctx.triggered[0].prop_id : '';
        const isUp = trig.indexOf('"rating":"up"') !== -1;
        return [
            isUp ? 'msg-feedback-btn active' : 'msg-feedback-btn',
            !isUp ? 'msg-feedback-btn active' : 'msg-feedback-btn',
        ];
    }
    """,
    Output({"type": "msg-feedback", "idx": MATCH, "rating": "up"}, "className"),
    Output({"type": "msg-feedback", "idx": MATCH, "rating": "down"}, "className"),
    Input({"type": "msg-feedback", "idx": MATCH, "rating": "up"}, "n_clicks"),
    Input({"type": "msg-feedback", "idx": MATCH, "rating": "down"}, "n_clicks"),
    prevent_initial_call=True,
)


@callback(
    Output("feedback-sink", "data"),
    Input({"type": "msg-feedback", "idx": ALL, "rating": ALL}, "n_clicks"),
    State("chat-store", "data"),
    State("user-store", "data"),
    State("active-conversation", "data"),
    prevent_initial_call=True,
)
def record_message_feedback(
    n_clicks_list: list[int | None],
    chat_history: dict[str, Any],
    user_store: dict[str, Any],
    active_id: str | None,
) -> Any:
    """Persist a thumbs up/down for an answer into episodic memory."""
    triggered = ctx.triggered_id
    triggered_value = ctx.triggered[0]["value"] if ctx.triggered else None
    if not isinstance(triggered, dict) or not triggered_value:
        return no_update

    user_id, _ = _current_user(user_store)
    if user_id is None:
        return no_update

    rating = triggered.get("rating")
    idx = triggered.get("idx")
    chat_history = chat_history or {}
    conv_id = (chat_history.get("thread_id")) or active_id
    answer = _answer_at(chat_history, idx)

    # Written immediately, before the user has said what was wrong, so a rating
    # given and then abandoned is never lost. When a reason follows,
    # `record_feedback_reason` appends the diagnosis as its own episode.
    episodic_store.record_feedback(
        user_id,
        conv_id,
        rating,
        (answer.get("content") or "")[:300] or None,
        question=answer.get("question"),
        route=answer.get("route"),
        turn_id=answer.get("turn_id"),
    )
    return {"idx": idx, "rating": rating}


# 6b. -------------------------- WHAT WENT WRONG (STRUCTURED FEEDBACK) -------------------------


# A thumbs-down opens the reason chips; a thumbs-up closes them again (the
# common case where a mis-click is corrected). Clientside so the panel appears
# with the pressed thumb rather than a round-trip later.
clientside_callback(
    """
    function(up, down) {
        const ctx = window.dash_clientside.callback_context;
        const trig = ctx.triggered.length ? ctx.triggered[0].prop_id : '';
        return trig.indexOf('rating":"down') === -1;
    }
    """,
    Output({"type": "fb-panel", "idx": MATCH}, "hidden"),
    Input({"type": "msg-feedback", "idx": MATCH, "rating": "up"}, "n_clicks"),
    Input({"type": "msg-feedback", "idx": MATCH, "rating": "down"}, "n_clicks"),
    prevent_initial_call=True,
)


clientside_callback(
    """
    function(n) { return n ? true : window.dash_clientside.no_update; }
    """,
    Output({"type": "fb-panel", "idx": MATCH}, "hidden", allow_duplicate=True),
    Input({"type": "fb-dismiss", "idx": MATCH}, "n_clicks"),
    prevent_initial_call=True,
)


@callback(
    Output({"type": "fb-ack", "idx": MATCH}, "children"),
    Input({"type": "fb-reason", "idx": MATCH, "reason": ALL}, "n_clicks"),
    Input({"type": "fb-send", "idx": MATCH}, "n_clicks"),
    State({"type": "fb-note", "idx": MATCH}, "value"),
    State("chat-store", "data"),
    State("user-store", "data"),
    State("active-conversation", "data"),
    prevent_initial_call=True,
)
def record_feedback_reason(
    _reason_clicks: list[int | None],
    _send_clicks: int | None,
    note: str | None,
    chat_history: dict[str, Any],
    user_store: dict[str, Any],
    active_id: str | None,
) -> Any:
    """Persist WHAT was wrong with an answer, not merely that something was.

    A rating alone cannot be acted on: "wrong period" is a timeframe bug worth a
    regression test and "hard to follow" is a writing problem, and one `rating`
    column cannot tell them apart. The chosen reason plus the user's own
    correction are appended as their own episode, carrying the question, route
    and answer so a reviewer can reconstruct the turn without the transcript.

    Nothing here changes behaviour on its own — a business rule learned from an
    unreviewed downvote is a rule nobody agreed to. This fills a review queue.
    """
    triggered = ctx.triggered_id
    if not isinstance(triggered, dict) or not (ctx.triggered and ctx.triggered[0].get("value")):
        return no_update

    user_id, _ = _current_user(user_store)
    if user_id is None:
        return no_update

    idx = triggered.get("idx")
    # The Send button carries no reason of its own; it submits a written note.
    reason = triggered.get("reason") or FREE_TEXT_REASON
    if not is_valid_reason(reason):
        return no_update

    note = (note or "").strip() or None
    # "Something else" carries no diagnosis of its own, so the note IS the
    # signal; without one there is nothing worth recording.
    if reason == FREE_TEXT_REASON and not note:
        return html.Span(
            "Tell us what was wrong, then press Send.", className="fb-ack-hint"
        )

    answer = _answer_at(chat_history, idx)
    episodic_store.record_feedback(
        user_id,
        (chat_history or {}).get("thread_id") or active_id,
        "down",
        note,
        reason=reason,
        question=answer.get("question"),
        route=answer.get("route"),
        answer=answer.get("content"),
        turn_id=answer.get("turn_id"),
    )
    logger.info("feedback reason recorded: reason=%s noted=%s", reason, bool(note))
    return feedback_ack(reason_label(reason), bool(note))


# 6c. -------------------------- ANSWER-TO-ACTION TOOLBAR -------------------------------------


def _driver_followup(question: str) -> str:
    """The "what drove this" question for a turn.

    Phrased to land on the driver answer shape, which keys off "why" / "what
    drove" — so the follow-up is written as ranked causes rather than as another
    general analysis of the same slice.
    """
    base = (question or "").strip().rstrip("?").strip()
    if not base:
        return "Why did that happen? Break down the drivers behind the last answer."
    return f"Why did that happen? Break down the biggest drivers behind: {base}"


def _rows_for_answer(chat_history: dict[str, Any], idx: Any) -> list[dict[str, Any]]:
    """The rows this answer was written from.

    A turn appends its answer first and its chart / overflow payloads straight
    after, so the rows are the ones between this answer and the next message that
    starts a new turn. Scanning forward beats stashing a second copy on the
    answer: the transcript is persisted per conversation, and rows are the
    largest thing in it.
    """
    messages = (chat_history or {}).get("messages", [])
    if not isinstance(idx, int):
        return []
    rows: list[dict[str, Any]] = []
    for message in messages[idx + 1:]:
        if message.get("type") in ("HumanMessage", "AIMessage", "Boardroom"):
            break
        # An Evidence message holds one entry per result set; the older shapes
        # hold a single list. Both are the rows this answer was written from.
        for view in message.get("views") or []:
            rows.extend(view.get("rows") or [])
        rows.extend(message.get("updated_query") or message.get("query_result") or [])
    return rows


@callback(
    Output("chat-store", "data", allow_duplicate=True),
    Output("trigger-gpt", "data", allow_duplicate=True),
    Output("is-thinking", "data", allow_duplicate=True),
    Output("boardroom-mode-store", "data", allow_duplicate=True),
    Input({"type": "answer-action", "idx": ALL, "action": "drivers"}, "n_clicks"),
    Input({"type": "answer-action", "idx": ALL, "action": "board"}, "n_clicks"),
    State("chat-store", "data"),
    prevent_initial_call=True,
)
def ask_from_answer(
    _driver_clicks: list[int | None],
    _board_clicks: list[int | None],
    chat_history: dict[str, Any],
) -> tuple[Any, Any, Any, Any]:
    """Re-ask from an answer: explore its drivers, or rebuild it as a board.

    Both send a question exactly the way the follow-up chips do, so the turn runs
    through the normal graph instead of a second path that would then have to be
    kept in step with it. "View as board" differs only in arming Boardroom Mode
    for that turn.
    """
    triggered = ctx.triggered_id
    if not isinstance(triggered, dict) or not (ctx.triggered and ctx.triggered[0].get("value")):
        return no_update, no_update, no_update, no_update

    action = triggered.get("action")
    answer = _answer_at(chat_history, triggered.get("idx"))
    question = (answer.get("question") or "").strip()
    if action == "drivers":
        # Try the arithmetic first. When the rows behind the answer carry two
        # periods and a dimension, the analysis IS the answer — instant, free,
        # and incapable of disagreeing with the figures above it. Only when they
        # do not do we spend a turn asking the model.
        analysis = answer_drivers.analyse(
            _rows_for_answer(chat_history, triggered.get("idx"))
        )
        if answer_drivers.is_supported(analysis):
            # Stored ON the answer: it is part of that finding, and appending it
            # as its own message would put it below the evidence card it explains.
            answer["contribution"] = analysis
            return chat_history, no_update, no_update, no_update
        question = _driver_followup(question)
    elif not question:
        # An answer from before this shipped carries no question to re-ask.
        return no_update, no_update, no_update, no_update

    chat_history = chat_history or {}
    chat_history.setdefault("thread_id", uuid.uuid4().hex[:12])
    chat_history.setdefault("messages", []).append(
        {"type": "HumanMessage", "content": question, "rephrased_content": None}
    )
    chat_history["followups"] = []
    return chat_history, True, True, action == "board"


@callback(
    Output("download-excel", "data", allow_duplicate=True),
    Input({"type": "answer-action", "idx": ALL, "action": "export"}, "n_clicks"),
    State("chat-store", "data"),
    prevent_initial_call=True,
)
def export_answer_rows(_clicks: list[int | None], chat_history: dict[str, Any]) -> Any:
    """Download the rows behind one answer as .xlsx."""
    triggered = ctx.triggered_id
    if not isinstance(triggered, dict) or not (ctx.triggered and ctx.triggered[0].get("value")):
        return no_update

    rows = _rows_for_answer(chat_history, triggered.get("idx"))
    if not rows:
        logger.info("export_answer_rows: no rows behind idx=%s", triggered.get("idx"))
        return no_update
    return dcc.send_data_frame(
        pd.DataFrame(rows).to_excel, "answer_data.xlsx", index=False
    )
