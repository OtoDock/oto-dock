"""A refusal rests what the vendor refused, and nothing more.

A limit whose ending names no window, or a model's window the account's reading does not back, rests the
session's own model family on that account for the usual cooldown, marked as a refusal no reading has explained
(``pool_limits.rest_unexplained``). A later reading of the account may widen that rest to the account or lengthen
it to the family's reset (``pool_limits.settle_rests``), never end it. A limit that names an account-wide window,
and a row the platform reads no windows of, rest the whole account as before.

Each race's events are calls the test makes in its order: the reading, the rebalance pass and a second limit. A
settle only adds to a rest, so the order of two threads reduces to these orders.
"""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import psycopg
import pytest

from core.events import turn_ending
from services.engines import (
    pool_limits,
    pool_moves,
    pool_rests,
    pool_state,
    subscription_pool as sp,
    subscription_windows as sw,
    token_fanout as tf,
)
from services.engines.pool_moves import Cause
from tests._pool_store import pool_store

LAYER = "claude-code-cli"
FABLE, OPUS, SONNET = "claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5"
_FAR_MS = int((time.time() + 8 * 3600) * 1000)


def _reset():
    for d in (sp._session_subscriptions, sp._session_binding_ctx, sp._session_scope_keys, sp._scope_recent,
              sp._session_bound_at, sp._session_token_expiry, sp._issued_token_expiry, sp._throttled_until,
              sp._throttled_hard, sp._window_rests, sp._scoped_rests, sp._scope_rebalance_last,
              sp._refresh_backoff, sp._session_moved_at, pool_state._session_models, pool_rests._unexplained):
        d.clear()
    sw.reset_poll_state()


def _row(sid, *, layer=LAYER, auth="oauth"):
    return {"id": sid, "layer": layer, "provider": "openai" if layer == "codex-cli" else "anthropic",
            "auth_type": auth, "owner_sub": "", "is_primary": 0, "status": "active", "active_sessions": 0}


def _sample(*, week=60.0, week_h=100.0, five=10.0, five_h=2.0, fable=40.0, opus=40.0, sonnet=10.0,
            at: float | None = None, reached=""):
    """One stored poll of an account, observed at ``at`` (unix seconds, now by default)."""
    observed = datetime.fromtimestamp(at if at is not None else time.time(), timezone.utc)
    now = datetime.now(timezone.utc)
    week_reset = (now + timedelta(hours=week_h)).isoformat()
    return {"observed_at": observed.isoformat(), "source": "poll",
            "five_hour_pct": five, "five_hour_resets_at": (now + timedelta(hours=five_h)).isoformat(),
            "seven_day_pct": week, "seven_day_resets_at": week_reset,
            "data": {"scoped": [{"key": "fable", "label": "Fable", "pct": fable, "resets_at": week_reset},
                                {"key": "opus", "label": "Opus", "pct": opus, "resets_at": week_reset},
                                {"key": "sonnet", "label": "Sonnet", "pct": sonnet, "resets_at": week_reset}],
                     "reached": reached, "plan": "max"}}


def _reading(layer=LAYER, **kw):
    """A sample as ``subscription_windows.record`` hands it to the pool: settled at its own instant."""
    w = sw.from_row(_sample(**kw), sw.window_specs(layer))
    return sw.effective(w, w.observed_at)


def _limit(window="", in_s: float | None = 3 * 86400, detail="You've hit your Fable limit"):
    at = (datetime.now(timezone.utc) + timedelta(seconds=in_s)).isoformat() if in_s is not None else ""
    return turn_ending.TurnEnding(reason=turn_ending.LIMIT, resets_at=at, window=window, detail=detail)


def _lands(sids, *, layer=None, payload=None, on_written=None, expected_sub_id=None):
    for s in sids:
        on_written(s)


class _Pool:
    """Four accounts of the platform pool. ``sub-a`` has room (the week at 60 %); the other three are past their
    marks for every model, ``sub-b`` at 99 % resetting first."""

    def __init__(self, store):
        self.store = store
        self.rows = {s: _row(s) for s in ("sub-a", "sub-b", "sub-c", "sub-d")}
        self.samples = {
            "sub-a": _sample(week=60.0, fable=99.0, opus=40.0),
            "sub-b": _sample(week=99.0, week_h=30, fable=99.0, opus=99.0, sonnet=99.0),
            "sub-c": _sample(week=98.5, week_h=60, fable=99.0, opus=99.0, sonnet=99.0),
            "sub-d": _sample(week=98.6, week_h=80, fable=99.0, opus=99.0, sonnet=99.0),
        }
        self.chats: dict[str, dict] = {}
        self.rebalances: list[str] = []
        store.list_platform_pool.side_effect = lambda layer, provider=None: [
            r for r in self.rows.values() if r["layer"] == layer]
        store.list_personal.return_value = []
        store.get_subscription.side_effect = self.rows.get
        store.get_subscription_consumption.return_value = 0.0
        store.get_credential_data.return_value = {"oauth_token": {"accessToken": "tok", "expiresAt": _FAR_MS}}
        store.latest_window_samples.side_effect = lambda ids, source=None, hints=False: (
            {} if hints else {s: self.samples[s] for s in ids if s in self.samples})

    def bind(self, sid, model, *, sub="sub-a", scope_key=None, layer=LAYER):
        sp._session_subscriptions[sid] = sub
        sp._session_binding_ctx[sid] = (layer, "")
        sp._session_scope_keys[sid] = scope_key or f"home:{sid}"
        pool_state._session_models[sid] = model
        self.chats[sid] = {"id": f"c-{sid}", "model": model}

    def where(self, sid):
        return sp._session_subscriptions[sid]


@pytest.fixture
def pool():
    _reset()
    real_request_poll = sw.request_poll

    def _ask(*a, **kw):
        asked = real_request_poll(*a, **kw)
        p.asked.append(asked)
        return asked
    with pool_store() as store:
        p = _Pool(store)
        p.asked = []
        with patch.object(sw, "is_enabled", return_value=True), \
                patch.object(sw, "_air_gapped", return_value=False), \
                patch.object(tf, "fan_out", side_effect=_lands), \
                patch.object(tf, "session_target", return_value=tf.CredentialFileTarget(layer=LAYER, host_dir="/x")), \
                patch.object(tf, "on_loop", return_value=True), \
                patch.object(sw, "request_poll", side_effect=_ask), \
                patch.object(pool_limits, "schedule_rebalance", side_effect=p.rebalances.append), \
                patch("storage.database.get_chat_by_session", side_effect=p.chats.get) as chat_rows:
            p.chat_rows = chat_rows
            yield p
    _reset()


def _unexplained(sub, scope):
    return (sub, scope) in pool_rests._unexplained


# ---------------------------------------------------------------------------
# An account at rest, and the readings that follow it
# ---------------------------------------------------------------------------

def test_a_models_limit_the_reading_cannot_explain_rests_that_model_only(pool):
    """A terminal's row names no window, the reading shows Fable at 99 %: Fable rests on the account, unexplained,
    for the usual cooldown. The Opus session keeps the account through the rebalance, the Fable session leaves."""
    pool.bind("s-fable", FABLE)
    pool.bind("s-opus", OPUS)
    out = pool_limits._rest_by_reading("s-fable", _limit(), from_row=True)
    assert out.window == ""
    assert not sp._is_throttled("sub-a")
    until, _at = sp._scoped_rests[("sub-a", "fable")]
    assert 0 < until - time.time() <= pool_rests._THROTTLE_COOLDOWN_S + 1
    assert _unexplained("sub-a", "fable")
    assert pool.rebalances == ["provider limit"] and pool.asked == [True]
    sp.rebalance_scopes(reason="provider limit")
    assert pool.where("s-opus") == "sub-a"
    assert pool.where("s-fable") != "sub-a"


def test_a_reading_after_the_rebalance_lengthens_the_family_rest(pool):
    pool.bind("s-fable", FABLE)
    pool.bind("s-opus", OPUS)
    pool_limits._rest_by_reading("s-fable", _limit(), from_row=True)
    sp.rebalance_scopes(reason="provider limit")
    pool.rebalances.clear()
    sp.settle_rests("sub-a", _reading(week=60.0, fable=100.0, at=time.time() + 1))
    until, _at = sp._scoped_rests[("sub-a", "fable")]
    assert until - time.time() > 50 * 3600                      # the family's reset, not the cooldown
    assert not _unexplained("sub-a", "fable") and not sp._is_throttled("sub-a")
    assert pool.rebalances == []
    sp.rebalance_scopes(reason="window exhausted")
    assert pool.where("s-opus") == "sub-a"


def test_a_reading_that_shows_the_week_full_widens_the_rest_and_moves_the_rest(pool):
    pool.bind("s-fable", FABLE)
    pool.bind("s-opus", OPUS)
    pool_limits._rest_by_reading("s-fable", _limit(), from_row=True)
    sp.rebalance_scopes(reason="provider limit")
    assert pool.where("s-opus") == "sub-a"
    pool.rebalances.clear()
    sp.settle_rests("sub-a", _reading(week=100.0, week_h=40, fable=100.0, at=time.time() + 1))
    assert sp._is_throttled("sub-a") and sp._window_rests["sub-a"][0] == "seven_day"
    assert 39 * 3600 < sp._throttled_until["sub-a"] - time.time() <= 40 * 3600
    assert not _unexplained("sub-a", "fable") and not _unexplained("sub-a", "")
    assert pool.rebalances == ["provider limit"]
    sp.rebalance_scopes(reason="provider limit")
    assert pool.where("s-opus") != "sub-a"


def test_a_widen_never_outlasts_the_windows_declared_length(pool):
    """A reset the reading carries past the window's own length rests the account that length at most."""
    pool.bind("s-fable", FABLE)
    pool_limits._rest_by_reading("s-fable", _limit(), from_row=True)
    sp.settle_rests("sub-a", _reading(week=100.0, week_h=10 * 24, at=time.time() + 1))
    week = sw.window_specs(LAYER)["seven_day"].length_s
    assert 0 < sp._throttled_until["sub-a"] - time.time() <= week + 1


def test_a_reading_before_the_rebalance_widens_first(pool):
    pool.bind("s-fable", FABLE)
    pool.bind("s-opus", OPUS)
    pool_limits._rest_by_reading("s-fable", _limit(), from_row=True)
    sp.settle_rests("sub-a", _reading(week=100.0, week_h=40, at=time.time() + 1))
    moves: list[str] = []
    tf.fan_out.side_effect = lambda sids, **kw: (moves.extend(sids), _lands(sids, **kw))
    sp.rebalance_scopes(reason="provider limit")
    assert sorted(moves) == ["s-fable", "s-opus"]
    assert pool.where("s-fable") != "sub-a" and pool.where("s-opus") != "sub-a"


def test_a_reading_older_than_the_rest_settles_nothing(pool):
    pool.bind("s-fable", FABLE)
    pool_limits._rest_by_reading("s-fable", _limit(), from_row=True)
    sp.settle_rests("sub-a", _reading(week=100.0, fable=100.0, at=time.time() - 60))
    assert not sp._is_throttled("sub-a")
    assert _unexplained("sub-a", "fable")
    assert sp._scoped_rests[("sub-a", "fable")][0] - time.time() <= pool_rests._THROTTLE_COOLDOWN_S + 1


def test_an_older_reading_arriving_second_adds_nothing_whose_reset_passed(pool):
    """Both readings were observed after the refusal. The newer one, with room, comes first; the older one shows
    the week full with a reset the clock has passed since: nothing widens."""
    now = time.time()
    sp._scoped_rests[("sub-a", "fable")] = (now + 800, now - 100)
    pool_rests._unexplained[("sub-a", "fable")] = now - 100
    sp.settle_rests("sub-a", _reading(week=5.0, fable=40.0, at=now - 5))
    older = sw.from_row(_sample(week=100.0, fable=40.0, at=now - 50), sw.window_specs(LAYER))
    older.windows["seven_day"] = sw.Window(100.0, datetime.fromtimestamp(now - 10, timezone.utc))
    sp.settle_rests("sub-a", sw.effective(older, older.observed_at))
    assert not sp._is_throttled("sub-a") and _unexplained("sub-a", "fable")


def test_a_reading_never_revives_an_ended_rest(pool):
    """An unexplained rest whose cooldown ended (its mark not yet dropped): a full reading adds nothing to it."""
    now = time.time()
    sp._scoped_rests[("sub-a", "fable")] = (now - 1, now - 901)
    pool_rests._unexplained[("sub-a", "fable")] = now - 901
    sp.settle_rests("sub-a", _reading(week=100.0, fable=100.0, at=now))
    assert not sp._is_throttled("sub-a") and ("sub-a", "fable") not in sp._scoped_rests
    assert not _unexplained("sub-a", "fable")


def test_an_unexplained_rest_keeps_its_cooldown_when_the_reading_shows_room(pool):
    pool.bind("s-fable", FABLE)
    pool_limits._rest_by_reading("s-fable", _limit(), from_row=True)
    held = sp._scoped_rests[("sub-a", "fable")]
    sp.settle_rests("sub-a", _reading(week=20.0, fable=10.0, at=time.time() + 1))
    assert sp._scoped_rests[("sub-a", "fable")] == held and _unexplained("sub-a", "fable")


def test_a_trusted_limit_explains_the_unexplained_rest(pool):
    """The log's 21:55:12: a headless session's own limit names Fable's window with its reset."""
    pool.bind("s-fable", FABLE)
    pool.bind("s-head", FABLE)
    pool_limits._rest_by_reading("s-fable", _limit(), from_row=True)
    sp.rest_after_limit("s-head", _limit("scoped:fable", in_s=3 * 86400))
    assert not _unexplained("sub-a", "fable")
    assert sp._scoped_rests[("sub-a", "fable")][0] - time.time() > 2 * 86400


def test_an_unexplained_limit_never_shortens_or_marks_a_longer_explained_rest(pool):
    pool.bind("s-head", FABLE)
    pool.bind("s-fable", FABLE)
    sp.rest_after_limit("s-head", _limit("scoped:fable", in_s=3 * 86400))
    held = sp._scoped_rests[("sub-a", "fable")]
    pool_limits._rest_by_reading("s-fable", _limit(), from_row=True)
    assert sp._scoped_rests[("sub-a", "fable")] == held and not _unexplained("sub-a", "fable")


def test_two_models_refused_in_one_second_rest_each_and_one_poll_is_asked(pool):
    pool.bind("s-fable", FABLE)
    pool.bind("s-opus", OPUS)
    pool.bind("s-sonnet", SONNET)
    pool.samples["sub-a"] = _sample(week=60.0, fable=99.0, opus=99.0)
    pool_limits._rest_by_reading("s-fable", _limit(), from_row=True)
    pool_limits._rest_by_reading("s-opus", _limit(detail="You've hit your Opus limit"), from_row=True)
    assert _unexplained("sub-a", "fable") and _unexplained("sub-a", "opus") and not sp._is_throttled("sub-a")
    assert pool.asked == [True, False]                          # the second meets the floor
    sp.rebalance_scopes(reason="provider limit")
    assert pool.where("s-fable") != "sub-a" and pool.where("s-opus") != "sub-a"
    assert pool.where("s-sonnet") == "sub-a"
    pool.rebalances.clear()
    sp.settle_rests("sub-a", _reading(week=100.0, week_h=40, at=time.time() + 1))
    assert sp._is_throttled("sub-a") and pool.rebalances == ["provider limit"]
    sp.rebalance_scopes(reason="provider limit")
    assert pool.where("s-sonnet") != "sub-a"


def test_a_second_limit_of_the_model_extends_the_first(pool):
    pool.bind("s-fable", FABLE)
    pool.bind("s-fable-2", FABLE)
    pool_limits._rest_by_reading("s-fable", _limit(), from_row=True)
    first_until, first_at = sp._scoped_rests[("sub-a", "fable")]
    time.sleep(0.01)
    pool_limits._rest_by_reading("s-fable-2", _limit(), from_row=True)
    until, at = sp._scoped_rests[("sub-a", "fable")]
    assert until > first_until and at > first_at
    assert pool_rests._unexplained[("sub-a", "fable")] == at


def test_repeated_readings_of_a_widen_that_extends_nothing_rebalance_nothing(pool):
    """The account's own cooldown outlasts a full five-hour window that resets in a minute: no reading of it
    schedules a pass."""
    pool.bind("s-none", "")
    sp.mark_subscription_throttled("s-none")
    assert _unexplained("sub-a", "")
    pool.rebalances.clear()
    for i in range(3):
        sp.settle_rests("sub-a", _reading(five=100.0, five_h=1 / 60, at=time.time() + 1 + i))
    assert pool.rebalances == [] and _unexplained("sub-a", "")


# ---------------------------------------------------------------------------
# Where the whole account still rests
# ---------------------------------------------------------------------------

def test_a_trusted_window_with_no_reset_rests_the_account(pool):
    pool.bind("s-fable", FABLE)
    pool_limits._rest_by_reading("s-fable", _limit("five_hour", in_s=None), from_row=False)
    assert sp._is_throttled("sub-a") and _unexplained("sub-a", "")
    assert ("sub-a", "fable") not in sp._scoped_rests


def test_a_key_row_rests_the_whole_key(pool):
    pool.rows["sub-a"] = _row("sub-a", auth="api_key")
    pool.bind("s-fable", FABLE)
    sp.rest_after_limit("s-fable", None, "You're out of usage credits")
    assert sp._is_throttled("sub-a") and ("sub-a", "fable") not in sp._scoped_rests


def test_with_the_setting_off_the_account_rests(pool):
    pool.bind("s-fable", FABLE)
    with patch.object(sw, "is_enabled", return_value=False):
        pool_limits._rest_by_reading("s-fable", _limit(), from_row=True)
    assert sp._is_throttled("sub-a") and ("sub-a", "fable") not in sp._scoped_rests


def test_a_session_with_no_model_rests_the_account(pool):
    pool.bind("s-none", "")
    pool_limits._rest_by_reading("s-none", _limit(), from_row=True)
    assert sp._is_throttled("sub-a") and _unexplained("sub-a", "")


def test_a_typed_limit_with_no_reset_rests_by_its_window(pool):
    pool.bind("s-fable", FABLE)
    sp.rest_after_limit("s-fable", _limit("scoped:fable", in_s=-60))
    assert _unexplained("sub-a", "fable") and not sp._is_throttled("sub-a")
    sp.rest_after_limit("s-fable", _limit("seven_day", in_s=-60))
    assert sp._is_throttled("sub-a") and _unexplained("sub-a", "")


def test_a_limit_read_from_the_error_text_rests_the_family_and_an_overload_the_account_briefly(pool):
    pool.bind("s-fable", FABLE)
    sp.rest_after_limit("s-fable", None, "Error 429: rate_limit_error")
    assert _unexplained("sub-a", "fable") and not sp._is_throttled("sub-a")
    sp.rest_after_limit("s-fable", None, "API Error: 529 Overloaded")
    assert sp._is_throttled("sub-a") and "sub-a" not in sp._throttled_hard and not _unexplained("sub-a", "")


def test_a_codex_limit_rests_the_account_and_a_full_window_widens_its_end(pool):
    pool.rows["sub-x"] = _row("sub-x", layer="codex-cli")
    pool.samples["sub-x"] = _sample(week=20.0, five=50.0)
    pool.bind("s-codex", "gpt-6.2-sol", sub="sub-x", layer="codex-cli")
    pool_limits._rest_by_reading("s-codex", _limit(in_s=None), from_row=False)
    assert sp._is_throttled("sub-x") and _unexplained("sub-x", "")
    sp.settle_rests("sub-x", _reading(layer="codex-cli", five=100.0, five_h=2, at=time.time() + 1))
    assert sp._window_rests["sub-x"][0] == "five_hour" and not _unexplained("sub-x", "")
    assert sp._throttled_until["sub-x"] - time.time() > 3600


def test_the_one_way_the_loop_rests_at_once(pool):
    """The pump takes a rest on the loop only when the pool's memory decides it."""
    pool.bind("s-fable", FABLE)
    assert pool_limits.rests_at_once("s-fable", _limit("five_hour", in_s=3600), "")
    assert not pool_limits.rests_at_once("s-fable", _limit("five_hour", in_s=-60), "")
    assert not pool_limits.rests_at_once("s-fable", _limit("", in_s=3600), "")
    assert not pool_limits.rests_at_once("s-fable", None, "Error 429: rate_limit_error")
    assert pool_limits.rests_at_once("s-fable", None, "API Error: 529 Overloaded")
    assert pool_limits.rests_at_once("s-fable", None, "connection reset by peer")


def test_a_late_reading_rests_the_family(pool, monkeypatch):
    """The reading the limit asks for comes after the pump's deadline: the refusal rests unexplained."""
    from types import SimpleNamespace
    pool.bind("s-fable", FABLE)
    monkeypatch.setattr(pool_limits, "LIMIT_ANSWER_S", 0.05)

    def _slow(*a, **kw):
        time.sleep(0.3)
        return a[1]
    monkeypatch.setattr(pool_limits, "_rest_by_reading", _slow)

    async def _no(*a, **kw):
        return False
    monkeypatch.setattr(pool_limits, "after_limit", _no)
    side = SimpleNamespace(session_id="s-fable", terminal=True, close_turn=lambda: None, last_ending=None,
                           show_card=_no)
    asyncio.run(pool_limits.follow_ending(side, _limit(), _limit(), {}, "limit"))
    assert _unexplained("sub-a", "fable") and not sp._is_throttled("sub-a")


# ---------------------------------------------------------------------------
# Groups, terminals and the chat's line
# ---------------------------------------------------------------------------

def test_a_group_sharing_one_file_moves_whole_on_one_models_rest(pool):
    """Two sessions with no home of their own share one sign-in file: one group, moved whole."""
    pool.bind("s-call-fable", FABLE, scope_key="local:/agents/a/workspace/.claude")
    pool.bind("s-call-opus", OPUS, scope_key="local:/agents/a/workspace/.claude")
    pool_limits._rest_by_reading("s-call-fable", _limit(), from_row=False)
    sp.rebalance_scopes(reason="provider limit")
    assert pool.where("s-call-fable") == pool.where("s-call-opus") != "sub-a"


def test_an_unexplained_family_rest_holds_no_other_terminal(pool):
    pool.bind("s-fable", FABLE)
    pool.bind("s-term", FABLE)
    pool_limits._rest_by_reading("s-fable", _limit(), from_row=True)
    assert sp.rest_ending_for("s-term") is None
    sp.settle_rests("sub-a", _reading(fable=100.0, at=time.time() + 1))
    held = sp.rest_ending_for("s-term")
    assert held is not None and held.window == "scoped:fable"


def test_the_move_after_an_unexplained_rest_says_usage(pool):
    pool.bind("s-fable", FABLE)
    pool_limits._rest_by_reading("s-fable", _limit(), from_row=True)
    words = pool_moves.window_words("sub-a", LAYER, frozenset({FABLE}), Cause.LIMIT)
    assert words == "usage"
    assert pool_moves.line(Cause.LIMIT, "", "", words, in_place=True) == (
        "This chat now runs on another account. The account it used reached its usage limit.")
    sp.settle_rests("sub-a", _reading(fable=100.0, at=time.time() + 1))
    assert pool_moves.window_words("sub-a", LAYER, frozenset({FABLE}), Cause.LIMIT) == "Fable"


def test_awaiting_reading_names_the_newest_running_refusal_and_drops_an_ended_one(pool):
    now = time.time()
    sp._scoped_rests[("sub-a", "fable")] = (now + 800, now - 100)
    pool_rests._unexplained[("sub-a", "fable")] = now - 100
    sp._scoped_rests[("sub-a", "opus")] = (now + 800, now - 10)
    pool_rests._unexplained[("sub-a", "opus")] = now - 10
    sp._scoped_rests[("sub-b", "fable")] = (now - 1, now - 901)
    pool_rests._unexplained[("sub-b", "fable")] = now - 901
    assert sp.awaiting_reading() == {"sub-a": now - 10}
    assert ("sub-b", "fable") not in pool_rests._unexplained


# ---------------------------------------------------------------------------
# A store that fails or answers late at a limit
# ---------------------------------------------------------------------------

def _away(*a, **kw):
    raise psycopg.OperationalError("the database is away")


def _side(sid, *, terminal=True):
    shown: list = []

    async def _show(ending, frame):
        shown.append(ending)
    return SimpleNamespace(session_id=sid, terminal=terminal, close_turn=lambda: None, last_ending=None,
                           show_card=_show), shown


async def _no(*a, **kw):
    return False


def test_a_store_that_fails_at_a_limit_rests_the_account_and_shows_the_card(pool):
    """Every read of the store raises while a terminal's limit is read: the account rests from memory and the
    card shows, as when the store answered nothing before."""
    pool.bind("s-fable", FABLE)
    pool.store.get_subscription.side_effect = _away
    pool.chat_rows.side_effect = _away
    side, shown = _side("s-fable")
    assert asyncio.run(pool_limits.follow_ending(side, _limit(), _limit(), {}, "limit")) is False
    assert sp._is_throttled("sub-a") and len(shown) == 1


def test_a_store_that_answers_late_twice_rests_the_account_from_memory(pool, monkeypatch):
    """The reading and then the refusal's own rest both outlast the deadline: the account rests from the pool's
    memory, within two deadlines, and the card shows."""
    pool.bind("s-fable", FABLE)
    monkeypatch.setattr(pool_limits, "LIMIT_ANSWER_S", 0.05)

    def _slow(*a, **kw):
        time.sleep(1.0)
    monkeypatch.setattr(pool_limits, "_rest_by_reading", _slow)
    monkeypatch.setattr(pool_limits, "rest_unexplained", _slow)
    side, shown = _side("s-fable")
    started = time.monotonic()
    asyncio.run(pool_limits.follow_ending(side, _limit(), _limit(), {}, "limit"))
    assert time.monotonic() - started < 0.8
    assert sp._is_throttled("sub-a") and len(shown) == 1
    assert pool.asked == []                                     # nothing read from the store
    assert pool.rebalances == ["provider limit"]


def test_a_limit_read_from_the_error_text_rests_the_account_when_the_store_fails(pool, monkeypatch):
    """The spawned road (a limit said only in an error's text) keeps its rest when the store fails."""
    pool.bind("s-fable", FABLE)
    pool.store.get_subscription.side_effect = _away
    monkeypatch.setattr(pool_limits, "after_limit", _no)
    side, _shown = _side("s-fable", terminal=False)
    text = "Error 429: rate_limit_error"
    ended = turn_ending.TurnEnding(reason=turn_ending.ERROR, detail=text)

    async def _go():
        await pool_limits.follow_ending(side, ended, None, {}, text)
        for _ in range(100):
            if sp._is_throttled("sub-a"):
                return
            await asyncio.sleep(0.02)
    asyncio.run(_go())
    assert sp._is_throttled("sub-a")


def test_a_nudge_after_an_ended_hard_rest_is_neither_hard_nor_marked(pool):
    pool.bind("s-opus", OPUS)
    now = time.time()
    sp._throttled_until["sub-a"] = now - 1
    sp._throttled_hard.add("sub-a")
    pool_rests._unexplained[("sub-a", "")] = now - 901
    sp.mark_subscription_throttled("s-opus", cooldown_s=sp._OVERLOAD_COOLDOWN_S)
    assert sp._is_throttled("sub-a")
    assert "sub-a" not in sp._throttled_hard and not _unexplained("sub-a", "")


def test_the_family_is_the_chats_model_when_the_limit_is_read(pool):
    """Today's choice: the family is the chat's model when the limit is read, not the model of the turn that
    was refused. A Fable turn refused after the chat's model was set to Opus rests Opus."""
    pool.bind("s-x", FABLE)
    pool.chats["s-x"]["model"] = OPUS
    pool_limits._rest_by_reading("s-x", _limit(), from_row=True)
    assert _unexplained("sub-a", "opus") and ("sub-a", "fable") not in sp._scoped_rests


# ---------------------------------------------------------------------------
# Rules the careful read found no test of
# ---------------------------------------------------------------------------

def test_the_pump_takes_an_unexplained_rest_off_the_loop(pool, monkeypatch):
    """A rest that reads the session's chat runs off the loop; one the pool's memory decides runs on it."""
    pool.bind("s-x", FABLE)
    threads: list[str] = []
    monkeypatch.setattr(pool_limits, "rest_after_limit", lambda *a, **kw: threads.append(
        threading.current_thread().name))
    monkeypatch.setattr(pool_limits, "after_limit", _no)

    async def _go(ending, typed, text):
        side, _shown = _side("s-x", terminal=False)
        await pool_limits.follow_ending(side, ending, typed, {}, text)
        for _ in range(100):
            if threads:
                break
            await asyncio.sleep(0.01)
        return threading.current_thread().name
    text = "Error 429: rate_limit_error"
    loop_thread = asyncio.run(_go(turn_ending.TurnEnding(reason=turn_ending.ERROR, detail=text), None, text))
    assert threads and threads[0] != loop_thread
    threads.clear()
    named = _limit("five_hour", in_s=3600)
    loop_thread = asyncio.run(_go(named, named, ""))
    assert threads == [loop_thread]


def test_a_late_reading_keeps_the_window_the_ending_named(pool, monkeypatch):
    """The reading comes too late for a terminal's five-hour limit: the account rests, as the ending names it."""
    pool.bind("s-fable", FABLE)
    monkeypatch.setattr(pool_limits, "LIMIT_ANSWER_S", 0.05)

    def _slow(*a, **kw):
        time.sleep(0.3)
        return a[1]
    monkeypatch.setattr(pool_limits, "_rest_by_reading", _slow)
    monkeypatch.setattr(pool_limits, "after_limit", _no)
    side, _shown = _side("s-fable")
    named = _limit("five_hour", in_s=3600)
    asyncio.run(pool_limits.follow_ending(side, named, named, {}, "limit"))
    assert sp._is_throttled("sub-a") and ("sub-a", "fable") not in sp._scoped_rests


def test_a_family_at_its_mark_does_not_lengthen_the_rest(pool):
    """Full means 100 % or the vendor's reached flag, never the mark."""
    pool.bind("s-fable", FABLE)
    pool_limits._rest_by_reading("s-fable", _limit(), from_row=True)
    held = sp._scoped_rests[("sub-a", "fable")]
    sp.settle_rests("sub-a", _reading(fable=98.5, at=time.time() + 1))
    assert sp._scoped_rests[("sub-a", "fable")] == held and _unexplained("sub-a", "fable")


def test_a_family_reset_the_clock_passed_does_not_lengthen_the_rest(pool):
    now = time.time()
    sp._scoped_rests[("sub-a", "fable")] = (now + 800, now - 100)
    pool_rests._unexplained[("sub-a", "fable")] = now - 100
    older = sw.from_row(_sample(fable=100.0, at=now - 50), sw.window_specs(LAYER))
    older.scoped = [sw.Scoped("fable", "Fable", 100.0, datetime.fromtimestamp(now - 10, timezone.utc))]
    sp.settle_rests("sub-a", sw.effective(older, older.observed_at))
    assert sp._scoped_rests[("sub-a", "fable")] == (now + 800, now - 100) and _unexplained("sub-a", "fable")


def test_a_lengthened_rest_never_outlasts_the_windows_length(pool):
    pool.bind("s-fable", FABLE)
    pool_limits._rest_by_reading("s-fable", _limit(), from_row=True)
    sp.settle_rests("sub-a", _reading(fable=100.0, week_h=10 * 24, at=time.time() + 1))
    week = sw.window_specs(LAYER)["seven_day"].length_s
    assert 2 * 86400 < sp._scoped_rests[("sub-a", "fable")][0] - time.time() <= week + 1


def test_an_air_gapped_install_rests_the_account(pool):
    pool.bind("s-fable", FABLE)
    with patch.object(sw, "_air_gapped", return_value=True):
        assert not sw.polled(pool.rows["sub-a"])
        pool_limits._rest_by_reading("s-fable", _limit(), from_row=True)
    assert sp._is_throttled("sub-a") and ("sub-a", "fable") not in sp._scoped_rests


def test_the_settle_never_raises(pool, caplog):
    with patch.object(pool_limits, "_add_to_unexplained", side_effect=RuntimeError("boom")):
        sp.settle_rests("sub-a", _reading(at=time.time() + 1))
    assert "settling the rests of subscription sub-a" in caplog.text


def test_the_settle_ends_before_it_adds(pool):
    """A reading that widens the account and shows the family with room: the family's rest is explained by the
    account's window and kept, never ended by the same reading."""
    pool.bind("s-fable", FABLE)
    pool_limits._rest_by_reading("s-fable", _limit(), from_row=True)
    sp.settle_rests("sub-a", _reading(week=100.0, week_h=40, fable=40.0, at=time.time() + 5))
    assert sp._is_throttled("sub-a") and ("sub-a", "fable") in sp._scoped_rests
    assert not _unexplained("sub-a", "fable")


def test_an_ended_account_rest_drops_its_mark(pool):
    pool.bind("s-none", "")
    sp.mark_subscription_throttled("s-none")
    assert _unexplained("sub-a", "")
    sp._throttled_until["sub-a"] = time.time() - 1
    assert not sp._is_throttled("sub-a") and not _unexplained("sub-a", "")


# ---------------------------------------------------------------------------
# An OpenAI API spend limit (Codex 0.172's three scopes)
# ---------------------------------------------------------------------------

#: Codex's own words for a project's spend limit (``codex-rs/protocol/src/error.rs``).
_PROJECT_LIMIT = "Your API project has reached its spend limit."


def _spend_limit_event() -> dict:
    """The error a Codex turn the project's spend limit refused gives the pump, through the translator."""
    from core.layers.codex import CodexEvent, CodexEventTranslator
    out = CodexEventTranslator().translate(CodexEvent(type="turn/completed", data={"turn": {
        "status": "failed", "error": {"message": _PROJECT_LIMIT, "codexErrorInfo": "projectSpendLimitExceeded"}}}))
    return out[0].data


def test_a_projects_spend_limit_rests_each_key_once_and_the_turn_ends_with_the_limit(pool, monkeypatch):
    """Two API keys of one OpenAI project, whose spend limit covers both. The first key's refusal rests it by
    the rule for a limit that names no reset (a key has no reading: the whole key, the usual cooldown, hard),
    and the turn goes on once on the other key. The project refuses that key too: it rests once, no key is
    left, and the turn ends with the limit's own sentence. Nothing starts again."""
    from core.session import session_kind
    from services.remote import chat_reload
    for sub in ("sub-k1", "sub-k2"):
        pool.rows[sub] = _row(sub, layer="codex-cli", auth="api_key")
    rests: list[str] = []
    real_rest = pool_limits._rest_account

    def _counted(sub_id, until, **kw):
        rests.append(sub_id)
        return real_rest(sub_id, until, **kw)
    monkeypatch.setattr(pool_limits, "_rest_account", _counted)
    continued: list[str] = []

    def _schedule(chat_id, **kw):
        # The continuation goes out marked, as ``chat_reload._resume`` marks it.
        continued.append(kw["old_sub"])
        chat_reload._limit_marks[chat_id] = time.monotonic()
        return True
    monkeypatch.setattr(chat_reload, "may_continue_after_limit", lambda chat_id, person: True)
    monkeypatch.setattr(chat_reload, "schedule_for_limit", _schedule)
    chat_reload._limit_marks.pop("c-key", None)
    shown: list = []

    async def _show(ending, frame):
        shown.append((ending, frame))
    side = SimpleNamespace(
        session_id="s-key", terminal=False, close_turn=lambda: None, last_ending=None, show_card=_show,
        cut_by_platform=False, run_id="", source_type=session_kind.DASHBOARD.source_type, turn_kind="",
        wake_person="user-1", driven_for="", driven_by="", limit_round_taken=False, chat_id="c-key",
        waits_for_account=False)

    def _turn_on(sub):
        pool.bind("s-key", "gpt-6.2-sol", sub=sub, layer="codex-cli")
        data = _spend_limit_event()
        typed = turn_ending.from_dict(data["ending"])
        return asyncio.run(pool_limits.follow_ending(side, typed, typed, data, data["message"]))

    try:
        assert _turn_on("sub-k1") is True
        assert rests == ["sub-k1"] and continued == ["sub-k1"] and shown == []
        rested_for = sp._throttled_until["sub-k1"] - time.time()
        assert sp._is_throttled("sub-k1") and "sub-k1" in sp._throttled_hard and _unexplained("sub-k1", "")
        assert sp._THROTTLE_COOLDOWN_S - 5 < rested_for <= sp._THROTTLE_COOLDOWN_S
        assert pool_limits.limit_continues("s-key")
        # The continuation starts on the pool's pick, the project's other key.
        assert _turn_on("sub-k2") is False
        assert rests == ["sub-k1", "sub-k2"] and continued == ["sub-k1"]
        assert not pool_limits.limit_continues("s-key")
        ((ending, frame),) = shown
        assert (ending.reason, ending.detail, ending.window, ending.resets_at) == (
            turn_ending.LIMIT, _PROJECT_LIMIT, "", "")
        assert frame["message"] == ending.line() == f"⚠ Usage limit reached. {_PROJECT_LIMIT}"
    finally:
        chat_reload._limit_marks.pop("c-key", None)


def test_a_spend_limit_rests_by_its_ending_and_never_by_its_text(pool):
    """The typed limit is the one rest: the error's words are not read for a second one, and the same words
    with no typed ending rest nothing (they hold none of the text class's limit markers)."""
    pool.rows["sub-k1"] = _row("sub-k1", layer="codex-cli", auth="api_key")
    pool.bind("s-key", "gpt-6.2-sol", sub="sub-k1", layer="codex-cli")
    data = _spend_limit_event()
    typed = turn_ending.from_dict(data["ending"])
    with patch.object(pool_limits, "throttle_cooldown_for", side_effect=AssertionError("read as text")):
        sp.rest_after_limit("s-key", typed, data["message"])
    assert sp._is_throttled("sub-k1") and _unexplained("sub-k1", "")
    assert sp.throttle_cooldown_for(_PROJECT_LIMIT) is None
