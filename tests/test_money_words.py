"""Every sentence about the buyer's money comes from `payment.money_words`.

Its inputs are only the record's history (what the wallet was seen to list,
when, and what this helper did), the present look at the wallet, and the
clock.  This file enumerates every combination of them the helper can reach
(dropping the families it never writes, each with its reason), and checks the
claim tags each sentence carries against a table of what that combination
ALLOWS, written by hand from one rule: a fact is said only if the inputs
entail it.  Then the four sequences of the fourth round, end to end through
the fake wallet, each of which printed a false sentence at 8a10739.

No real wallet or network is touched; the clock is the fixture's.
"""
from __future__ import annotations
import itertools
import re
from pathlib import Path

import pytest

from lib import payment
from lib.payment import (ASKED_WALLET, CLAIM_TAGS, COINS_AT_DOOR, COINS_FREE, COINS_HELD,
                         LAST_SEEN, LISTS_NOTHING, LISTS_SENT, LISTS_UNKNOWN, LISTS_UNSENT,
                         LOOK_FAILED, LOOKS, MAYBE_PAID, NEVER_SENT, NOT_PAID,
                         NOT_SENT_YET, NOTHING_TO_RUN, OPERATOR_CAN_TAKE, OPERATOR_IF, PAID,
                         PRESENTING, RETRY_OFFERED, SENT_TO_DOOR, WALLET_MADE, WALLET_UNKNOWN,
                         History, money_words)

TXID = "ab" * 32
EXP = 10_000.0
CLOCKS = (payment.CLOCK_OPEN, payment.CLOCK_GRACE, payment.CLOCK_LATER)
DOORS = (None, "expired", "expired-after", "replayed", "replayed-lost", "unresolved")
ASKED = (LISTS_SENT, LISTS_UNSENT, LISTS_NOTHING, LOOK_FAILED)


def _histories():
    """Every history the record can hold."""
    base = dict(sats=5, host="door.example.test", expires_at=EXP)
    for call in ("refused", "unreachable", "no-answer"):
        yield History("none", call=call, **base)
    for txid in (TXID, ""):
        yield History("unsent", txid=txid, status="unsigned", seen_at=EXP - 100, **base)
    for status in ("failed", "gone"):
        yield History("gone", status=status, seen_at=EXP - 50, **base)
    # Every status a sent finding can hold (_SPENT_STATUSES).
    for txid, failed_at, status in itertools.product((TXID, ""), (None, EXP - 20),
                                                     ("sending", "unproven", "completed")):
        yield History("sent", txid=txid, status=status, seen_at=EXP - 100,
                      failed_at=failed_at, **base)
    # A made payment may keep a failed_at: a found payment listed failed and then
    # fetched and presented (_present_payment does not clear the mark).
    for sends, door, failed_at in itertools.product((0, 1, 2), DOORS, (None, EXP - 20)):
        yield History("made", txid=TXID, sends=sends, door=door, failed_at=failed_at, **base)


# --- the combinations the helper never reaches, each with its reason ---

UNREACHABLE = [
    ("a look that lists a sent or unsent action makes it the record's finding "
     "(_wallet_lists), so a history of none or gone never meets one",
     lambda h, look, why: h.kind in ("none", "gone") and look in (LISTS_SENT, LISTS_UNSENT)),
    ("an unsent finding now listed only failed or not at all becomes gone, and one "
     "listed sent becomes sent (_wallet_lists)",
     lambda h, look, why: h.kind == "unsent" and look in (LISTS_SENT, LISTS_NOTHING, LOOK_FAILED)),
    ("a sent listing clears wallet_failed_at (_wallet_lists)",
     lambda h, look, why: h.kind == "sent" and h.failed_at is not None and look == LISTS_SENT),
    ("a made payment is createAction's answer, which the wallet sends: it is never "
     "listed unsent (this helper never asks for noSend)",
     lambda h, look, why: h.kind == "made" and look == LISTS_UNSENT),
    ("the door's answer comes to a send: a door word with no send is never written",
     lambda h, look, why: h.kind == "made" and h.door is not None and h.sends == 0),
    ("the reason a found payment was not delivered is given only for a sent finding",
     lambda h, look, why: why is not None and h.kind != "sent"),
]


def _reachable(h, look, why) -> bool:
    return not any(rule(h, look, why) for _, rule in UNREACHABLE)


def allowed(h: History, look: str, clock: str) -> set:
    """The claims the inputs entail, by the rule; nothing else may be said."""
    ok = {MAYBE_PAID, LAST_SEEN}                       # saying less is never false
    asked = look in ASKED
    if asked:
        ok.add(ASKED_WALLET)
    if look == LISTS_UNKNOWN:
        ok.add(WALLET_UNKNOWN)
    # Nothing was paid, the coins are the buyer's: only when the wallet lists
    # nothing (or only failed) now and never listed a sent one; or a dropped
    # unsent payment, dated to the look that saw it go.
    if (asked and look in (LISTS_NOTHING, LOOK_FAILED) and h.kind in ("none", "gone")) or (
            h.kind == "gone"):
        ok |= {NOT_PAID, COINS_FREE}
    # Held and not sent: only while the wallet lists it unsent now.
    if look == LISTS_UNSENT and h.kind == "unsent":
        ok |= {NOT_SENT_YET, COINS_HELD}
    if h.kind in ("sent", "made"):
        ok |= {WALLET_MADE, OPERATOR_IF}
        if _flat(h, look):
            ok |= {COINS_AT_DOOR, OPERATOR_CAN_TAKE}
        if clock == payment.CLOCK_OPEN and h.txid:
            ok |= {PRESENTING, RETRY_OFFERED}
    if h.kind == "made" and h.sends > 0:
        ok.add(SENT_TO_DOOR)
    if h.kind in ("sent", "made") and h.sends == 0:
        ok.add(NEVER_SENT)
    # Nothing to run again: never while the quote is open (a presentation, or
    # a payment appearing, is still possible).
    if clock != payment.CLOCK_OPEN:
        ok.add(NOTHING_TO_RUN)
    assert PAID not in ok                              # no input here entails "you have paid"
    return ok


def _flat(h: History, look: str) -> bool:
    """May a sent or made payment be said flat to be at the door, for the operator
    to take in (COINS_AT_DOOR, OPERATOR_CAN_TAKE)?  One rule per line:"""
    # sent (no bytes held; the source never served it): only if the present look lists it sent.
    if h.kind == "sent":
        return look == LISTS_SENT
    # made, listed as sent now: yes.
    if look == LISTS_SENT:
        return True
    # made, not asked or could not be asked, the wallet's own answer held, never
    # listed failed: yes (dated: LAST_SEEN or WALLET_UNKNOWN, see _required).
    if look in (LISTS_UNKNOWN, payment.LOOK_NOT) and h.failed_at is None:
        return True
    # made, any other look (not listed, listed unsent, listed failed, or failed before): no.
    return False


def _required(h: History, look: str, clock: str) -> set:
    """What the sentence must say: the unknown said as unknown, the conditional
    said wherever the flat claim is not allowed."""
    need = set()
    # Could not be asked: said, for every history.
    if look == LISTS_UNKNOWN:
        need.add(WALLET_UNKNOWN)
    if look == LISTS_UNKNOWN and h.kind in ("none", "unsent"):
        need.add(MAYBE_PAID)
    # A sent or made payment not allowed the flat claim gets the conditional:
    # "if the network took it, the operator can take it in; if not, nothing was paid".
    if h.kind in ("sent", "made") and not _flat(h, look):
        need |= {OPERATOR_IF, MAYBE_PAID}
    if h.kind == "gone" and look not in ASKED:
        need.add(LAST_SEEN)
    return need


COMBOS = [(h, look, clock, why)
          for h in _histories() for look in LOOKS for clock in CLOCKS
          for why in (None, "the source refused it")
          if _reachable(h, look, why)]


def test_the_table_reaches_every_history_and_look():
    kinds = {(h.kind, look) for h, look, _, _ in COMBOS}
    assert {kind for kind, _ in kinds} == {"none", "unsent", "gone", "sent", "made"}
    assert len(COMBOS) > 400 and set(CLAIM_TAGS) >= {PAID, NOT_PAID, COINS_HELD}


@pytest.mark.parametrize("h,look,clock,why", COMBOS)
def test_every_sentence_claims_only_what_its_inputs_allow(h, look, clock, why):
    said = money_words(h, look, clock, why)
    assert said.text and said.tags <= set(CLAIM_TAGS)
    extra = said.tags - allowed(h, look, clock)
    assert not extra, (extra, said.text)
    missing = _required(h, look, clock) - said.tags
    assert not missing, (missing, said.text)
    # A flat claim on a look this run did not make is dated to the wallet's answer.
    if COINS_AT_DOOR in said.tags and look == payment.LOOK_NOT:
        assert LAST_SEEN in said.tags, said.text
    # No sentence names an empty txid, and none carries an em dash.
    assert "payment  " not in said.text and "payment None" not in said.text
    assert "\u2014" not in said.text
    if PRESENTING in said.tags:
        assert clock == payment.CLOCK_OPEN


def _strings_outside_money_words() -> str:
    """Every string in a function of payment.py outside money_words (docstrings left
    out; the module's PAID_ANSWERS table is README's text, not a printed sentence)."""
    import ast
    tree = ast.parse(Path(payment.__file__).read_text())
    inside, docs = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.ClassDef, ast.Module)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                docs.add(id(body[0].value))
        if isinstance(node, ast.FunctionDef) and node.name == "money_words":
            inside |= {id(sub) for sub in ast.walk(node)}
    functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)]
    return "\n".join(node.value for function in functions for node in ast.walk(function)
                     if isinstance(node, ast.Constant) and isinstance(node.value, str)
                     and id(node) not in inside and id(node) not in docs)


def test_every_money_sentence_site_goes_through_the_one_function():
    """No site writes a money sentence of its own: the words that make the claims
    exist only inside money_words."""
    outside = _strings_outside_money_words()
    for words in ("has not sent it", "held by the wallet", "can take it in",
                  "nothing to run again", "may have taken", "may have paid",
                  "nothing was paid", "Nothing was paid", "no payment for this request",
                  "made no payment", "is UNKNOWN", "presenting it", "derived key",
                  "made payment", "never sent", "it was sent", "not paid", "is paid"):
        assert words not in outside, words


# --- item 4 of the reads' notes ---

def test_no_retry_line_when_the_command_would_refuse(monkeypatch, tmp_path):
    """Item 4: a send whose record cannot be written after the window offers no
    retry-payment line (the command refuses a closed window)."""
    record = {"txid": TXID, "expires_at": 0.0, "sends": 1, "method": "POST",
              "url": "https://door.example.test/paid",
              "headers": {}, "body": None, "transport": "header"}
    monkeypatch.setattr(payment, "_save_or_name", lambda record, path: "; disk full")
    # The send loop lets this send start (a late send after a lost answer); by the
    # time its record fails to be written, the window has closed.
    opens = iter([True])
    monkeypatch.setattr(payment, "_window_open", lambda record: next(opens, False))
    with pytest.raises(payment.PaymentError) as stop:
        payment._send_pending(record, tmp_path / "r.json", 0)
    assert "Nothing was sent on this try." in str(stop.value)
    assert "retry-payment" not in str(stop.value)


def test_presenting_is_not_said_after_the_quote():
    """Item 4: "presenting it" only while the quote is open."""
    h = History("sent", txid=TXID, status="sending", seen_at=EXP - 100, sats=5,
                host="door.example.test", expires_at=EXP)
    assert "presenting it" in money_words(h, LISTS_SENT, payment.CLOCK_OPEN).text
    for clock in (payment.CLOCK_GRACE, payment.CLOCK_LATER):
        assert "presenting it" not in money_words(h, LISTS_SENT, clock).text
    assert re.search(r"nothing to run again", money_words(h, LISTS_SENT,
                                                          payment.CLOCK_LATER).text)


# --- a sentence is its tags' clauses, and nothing else ---

def _composed(said, h, why) -> str:
    """The sentence rebuilt from its parts: each part's words are its tag's
    clause (MONEY_CLAUSES), joined by connecting words that claim nothing."""
    clauses = getattr(payment, "MONEY_CLAUSES", {})
    connectors = getattr(payment, "CONNECTORS", ())
    out = []
    for joiner, tag, form in getattr(said, "parts", ()):
        assert joiner in connectors, joiner
        out.append(joiner + clauses[tag][form](h, why))
    return "".join(out)


@pytest.mark.parametrize("h,look,clock,why", COMBOS)
def test_every_sentence_is_the_composition_of_its_tags_clauses(h, look, clock, why):
    said = money_words(h, look, clock, why)
    assert said.text == _composed(said, h, why), said.text
    assert said.tags == frozenset(tag for _, tag, _ in said.parts)


def test_money_words_holds_no_words_of_its_own():
    """Every string in money_words is a connector or a one-word name (a form, a
    door's word, a call's end): the words that make a claim live only in
    MONEY_CLAUSES, one entry per tag."""
    import ast
    import inspect
    import textwrap
    tree = ast.parse(textwrap.dedent(inspect.getsource(money_words)))
    func = tree.body[0]
    doc = func.body[0].value if isinstance(func.body[0], ast.Expr) else None
    connectors = set(getattr(payment, "CONNECTORS", ()))
    own = [node.value for node in ast.walk(func)
           if isinstance(node, ast.Constant) and isinstance(node.value, str) and node is not doc
           and node.value not in connectors and not re.fullmatch(r"[a-z_-]+", node.value)]
    assert own == [], own
    assert set(payment.MONEY_CLAUSES) <= set(CLAIM_TAGS)
