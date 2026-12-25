"""Every sentence about the buyer's money comes from `payment.money_words`, and
says only what a named source told the helper, what the helper did, what to
do next, or a conditional: never where the money is.

This file enumerates every record history the helper can write, every look
at the wallet and every clock, builds the record each history comes from, and
checks, for each combination:

- the sentence is exactly the (tag, form) set the table below gives for it
  (`expected`), each clause of one of the four kinds;
- a SEEN clause is said only when that source said that thing, and carries
  its time; a DID clause only when the record says the helper did it;
- the instruction (DO) is the one for the verdict `earlier_answer` gives for
  that record, that look and that clock: what `pay` would do next.

No real wallet or network is touched; the clock is the test's.
"""
from __future__ import annotations
import itertools
import re

import pytest

from lib import payment
from lib.payment import (CLAUSE_KIND, COND, DO, DOOR, HELPER, IF, KINDS, LISTS_NOTHING,
                         LISTS_SENT, LISTS_UNKNOWN, LISTS_UNSENT, LOOK_FAILED, LOOK_NOT, LOOKS,
                         MONEY_CLAUSES, NEXT, NEXT_FOR, SEEN, SOURCE, WALLET, DID, History,
                         money_words)

TXID = "ab" * 32
EXP = 10_000.0
MADE_AT, SEEN_AT, FAILED_AT, DOOR_AT, SOURCE_AT = EXP - 300, EXP - 100, EXP - 20, EXP - 10, EXP - 5
CLOCKS = {payment.CLOCK_OPEN: EXP - 60, payment.CLOCK_GRACE: EXP + 60,
          payment.CLOCK_LATER: EXP + payment.SHEET_GRACE + 60}
DOORS = (None, "expired", "expired-after", "replayed", "replayed-lost", "unresolved",
         "refunded", "delivered", "refund-saved")
ASKED = (LISTS_SENT, LISTS_UNSENT, LISTS_NOTHING, LOOK_FAILED)
STATE_OF_DOOR = {"expired": "expired-unclaimed", "expired-after": "expired-after-send",
                 "replayed": "replayed-unconfirmed", "replayed-lost": "replayed-unconfirmed",
                 "unresolved": "terminal-unresolved", None: "presenting",
                 "refunded": "refunded", "delivered": "delivered", "refund-saved": "presenting"}
ROUTE = "https://door.example.test/status/1"


NO_SLOT = History("made", txid=TXID, sends=1, door="delivered", door_at=DOOR_AT, said="no slot",
                  sats=5, host="door.example.test", expires_at=EXP, made_at=MADE_AT)
STORED = NO_SLOT._replace(said="stored", slot_until=EXP * 9)


def _histories():
    """Every history a record can hold."""
    base = dict(sats=5, host="door.example.test", expires_at=EXP, made_at=MADE_AT)
    for call in ("refused", "unreachable", "no-answer"):
        yield History("none", call=call, **base)
    # An answer that may stand beside a transaction: the txids it named, if any.
    for txids in ((TXID,), (TXID, "cd" * 32), ()):
        stands = dict(base, call=payment.STANDS, txids=txids)
        yield History("none", **stands)
        yield History("unsent", txid=TXID, status="unsigned", seen_at=SEEN_AT, **stands)
        yield History("gone", status="gone", seen_at=SEEN_AT, **stands)
    for txid in (TXID, ""):
        yield History("unsent", txid=txid, status="unsigned", seen_at=SEEN_AT, **base)
    for status in ("failed", "gone"):
        yield History("gone", status=status, seen_at=SEEN_AT, **base)
    for txid, failed_at, status, why in itertools.product(
            (TXID, ""), (None, FAILED_AT), ("sending", "unproven", "completed"),
            (None,) + payment.WHY_FORMS):
        if why is not None and not txid:
            continue                    # a reason not to present is written only with a txid
        yield History("sent", txid=txid, status=status, seen_at=SEEN_AT, failed_at=failed_at,
                      why=why, why_detail="the bundle ends early" if "refused" in (why or "")
                      else "", why_at=SOURCE_AT if why == "not_had" else None, **base)
    for sends, door, failed_at, found, routes in itertools.product(
            (0, 1, 2), DOORS, (None, FAILED_AT), (False, True), ((), (ROUTE,))):
        if door is not None and sends == 0:
            continue                    # a door's answer comes to a send
        yield History("made", txid=TXID, sends=sends, door=door, failed_at=failed_at,
                      said="HTTP 409 ERR_PAYMENT_REPLAYED replayed" if door else "",
                      door_at=DOOR_AT if door else None, found=found,
                      status="sending" if found else None, seen_at=SEEN_AT if found else None,
                      lost=door in ("replayed-lost", "expired-after") and sends == 1,
                      routes=routes, **base)
    # A paid upload whose file is not known stored: its place live, expired, never named.
    for door, slot_until in itertools.product(("delivered", "refunded", "refund-saved"),
                                              (EXP + 604_000, EXP - 100, None)):
        yield History("made", txid=TXID, sends=1, door=door, door_at=DOOR_AT, said="HTTP 200",
                      slot_until=slot_until, **base)
    yield NO_SLOT
    yield STORED
    # A served answer with a refund beside it: how much came back, or not known (0).
    for back in (3, 0):
        yield History("made", txid=TXID, sends=1, door="delivered", door_at=DOOR_AT, back=back,
                      said="HTTP 200", **base)


UNREACHABLE = [
    ("a look that lists a sent or unsent action makes it the record's finding "
     "(_wallet_lists), so a history of none or gone never meets one",
     lambda h, look: h.kind in ("none", "gone") and look in (LISTS_SENT, LISTS_UNSENT)),
    ("an unsent finding now listed only failed or not at all becomes gone, and one "
     "listed sent becomes sent (_wallet_lists)",
     lambda h, look: h.kind == "unsent" and look in (LISTS_SENT, LISTS_NOTHING, LOOK_FAILED)),
    ("a sent listing clears wallet_failed_at (_wallet_lists)",
     lambda h, look: h.kind == "sent" and h.failed_at is not None and look == LISTS_SENT),
    ("a made payment is createAction's answer, which the wallet sends: it is never "
     "listed unsent (this helper never asks for noSend)",
     lambda h, look: h.kind == "made" and look == LISTS_UNSENT),
]


def _record_of(h: History) -> dict:
    """The record this history is read from (payment._history)."""
    record = {"request_id": "r", "server": f"https://{h.host}", "url": f"https://{h.host}/x",
              "satoshis": h.sats, "expires_at": h.expires_at, "created_at": h.made_at,
              "wallet_call": h.call if h.call != "no-answer" else None, "sends": h.sends,
              "txids": list(h.txids) or None}
    if h.kind == "made":
        record.update(payment={"transaction": "AA=="}, txid=h.txid, state=STATE_OF_DOOR[h.door],
                      answer_lost=h.lost, terminal_at=h.door_at, transport="header")
        if h.door:
            record.update(server_status=409, server_code="ERR_PAYMENT_REPLAYED",
                          server_message="replayed")
        if h.door in ("refunded", "delivered"):
            record.update(closed_at=h.door_at, terminal_at=None)
        if h.back is not None:
            record["refunds"] = [{"txid": TXID, "satoshis": h.back or None, "in_answer": True}]
        if h.door == "refund-saved":
            record["response"] = {"status": 500}
        if h.said == "no slot":
            record["upload"] = {"file": "/f"}
        elif h.said == "stored":
            record["upload"] = {"stored_at": MADE_AT, "hosted_until": h.slot_until}
        elif h.said == "HTTP 200":
            record["upload"] = {"file": "/f", "uploadURL": "https://storage.example.test/b/k",
                                "expires_at": h.slot_until}
        if h.found:
            record.update(wallet_answer="found", wallet_status=h.status,
                          wallet_seen_at=h.seen_at, transaction_source="source.example.test")
        if h.routes:
            record["door_routes"] = {"status_url": h.routes[0]}
    elif h.kind != "none":
        record.update(state="wallet-answer-lost", wallet_answer="found", txid=h.txid,
                      wallet_status=h.status, wallet_seen_at=h.seen_at)
        if h.why is not None:
            record.update(UNDELIVERED="the record's sentence", undelivered_why=h.why,
                          undelivered_detail=h.why_detail, undelivered_at=h.why_at)
    else:
        record["state"] = "wallet-answer-lost"
    if h.failed_at is not None:
        record["wallet_failed_at"] = h.failed_at
    return {key: value for key, value in record.items() if value is not None}


def _verdict(h: History, look: str, clock: str) -> tuple:
    return payment.earlier_answer(_record_of(h), CLOCKS[clock], lambda: payment._LISTED[look])


COMBOS = [(h, look, clock) for h in _histories() for look in LOOKS for clock in CLOCKS
          if not any(rule(h, look) for _, rule in UNREACHABLE)]


def _said(h, look, clock):
    asked = None if look == LOOK_NOT else CLOCKS[clock]
    h = h._replace(asked_at=asked)
    return h, money_words(h, look, clock, _verdict(h, look, clock))


# A STOP whose record holds no payment, and what it says to do instead.
DO_FOR_STOP = {"unknown": "stop_ask", "unsent-unknown": "stop_ask", "unsent": "stop_unsent",
               payment.STANDS: "stop_stands"}
STOP_WITHOUT_PAYMENT = set(DO_FOR_STOP)
# A paid upload whose result has not been given: what to do.
DO_FOR_SLOT = {"slot": "slot", "stored": "stored", "slot-expired": "slot_expired", "no-slot": "no_slot"}


def expected(h: History, look: str, clock: str, verdict: tuple) -> set:
    """THE TABLE: the exact (tag, form) pairs the sentence is, one rule a line."""
    answer, reason = verdict
    out = set()
    # SEEN, the wallet, from the record: its answer, or what it listed, and when.
    if h.kind == "made":
        out.add((WALLET, "listed_sent" if h.found else "answered"))
    if h.kind == "sent":
        out.add((WALLET, "listed_sent"))
    if h.kind == "unsent":
        out.add((WALLET, "listed_unsent"))
    if h.kind == "gone":
        out.add((WALLET, "gone_failed" if h.status == "failed" else "gone_nowhere"))
    if h.kind == "none" and h.call == "refused":
        out.add((WALLET, "refused"))
    if h.call == payment.STANDS and h.kind in ("none", "unsent", "gone"):
        out.add((WALLET, payment.STANDS))
    if h.kind in ("sent", "made") and h.failed_at is not None and look != LOOK_FAILED:
        out.add((WALLET, "failed_at"))
    # DID: what the helper did with it; SEEN: the door's and the source's words.
    if h.kind == "made":
        out.add((HELPER, "presented" if h.sends else "not_presented"))
        if h.sends and h.lost:
            out.add((HELPER, "lost"))
        if h.door:
            out.add((DOOR, "expired" if h.door.startswith("expired") else
                     "delivered_part" if h.back else "delivered_back" if h.back == 0 else
                     h.door.replace("-", "_") if h.door in ("refunded", "delivered", "refund-saved")
                     else "said"))
    if h.kind == "sent":
        if h.why == "not_had":
            out |= {(SOURCE, "not_had"), (HELPER, "not_had")}
        elif h.why:
            out.add((HELPER, h.why))
        elif not h.txid:
            out.add((HELPER, "no_txid"))
        elif clock == payment.CLOCK_OPEN and answer == payment.RESUME and look == LISTS_SENT:
            out.add((HELPER, "presenting"))
        else:
            out.add((HELPER, "not_presented"))
    if h.kind == "unsent":
        out.add((HELPER, "not_presented"))
    # SEEN, the wallet, now: exactly what this run's look gave.
    if look == LISTS_UNKNOWN:
        out.add((WALLET, "unknown"))
    if look == LOOK_NOT and h.kind == "none" and h.call != "refused":
        out.add((HELPER, "not_asked"))
    if look in ASKED and h.kind in ("sent", "made") and not (h.kind == "sent" and look == LISTS_SENT):
        out.add((WALLET, {LISTS_SENT: "now_sent", LOOK_FAILED: "now_failed",
                          LISTS_UNSENT: "now_unsent", LISTS_NOTHING: "now_unlisted"}[look]))
    if look in ASKED and h.kind == "none":
        out.add((WALLET, "only_failed" if look == LOOK_FAILED else "none"))
    # IF: a record pay passes over that may hold a payment, or a stop with a payment
    # in its record; never one the door delivered or refunded.
    if ((answer == payment.IGNORE and reason not in ("served", "saved-refund", *DO_FOR_SLOT) and (
            h.kind != "none" or h.call == "no-answer" or look == LOOK_FAILED))
            or (answer == payment.STOP and reason not in STOP_WITHOUT_PAYMENT)) \
            and h.door not in ("delivered", "refunded"):
        out.add((COND, "network"))
    # DO: the verdict's instruction (a STOP's by its reason), and the extras that
    # follow from the same state.
    out.add((NEXT, DO_FOR_SLOT[reason] if reason in DO_FOR_SLOT
             else DO_FOR_STOP.get(reason, "stop") if answer == payment.STOP
             else NEXT_FOR[answer]))
    if answer == payment.STOP and h.routes:
        out.add((NEXT, "routes"))
    if answer == payment.STOP and clock == payment.CLOCK_OPEN and h.txid and (
            (h.kind == "sent" and reason == "undelivered")
            or (h.kind == "made" and h.door in ("replayed", "replayed-lost", "unresolved"))):
        out.add((NEXT, "retry"))
    if answer == payment.STOP and h.kind == "made" and h.door == "expired":
        out.add((NEXT, "import"))
    if reason == "saved-refund" or (reason in DO_FOR_SLOT and h.door == "refund-saved"):
        out.add((NEXT, "import_saved"))
    return out


def test_the_table_reaches_every_history_look_and_verdict():
    kinds = {h.kind for h, _, _ in COMBOS}
    answers = {_verdict(h, look, clock)[0] for h, look, clock in COMBOS}
    assert kinds == {"none", "unsent", "gone", "sent", "made"}
    assert answers == {payment.RESUME, payment.WAIT, payment.STOP, payment.IGNORE}
    assert len(COMBOS) > 1000, len(COMBOS)
    used = {(tag, form) for h, look, clock in COMBOS for _, tag, form in _said(h, look, clock)[1].parts}
    history_forms = {(tag, form) for tag, forms in MONEY_CLAUSES.items() for form in forms}
    site_forms = {(tag, form) for tag, form in history_forms if form in SITE_FORMS}
    assert history_forms - site_forms == used, (history_forms - site_forms) ^ used


# The forms a call site uses (payment.words), not money_words.
SITE_FORMS = {"unreachable", "error", "upload", "no_request", "no_new", "presented_none",
              "not_this_try", "lost_answer", "waiting", "keeps_looking", "paying", "resuming",
              "another_run", "another_starting", "another_begun", "another_presenting",
              "save_failed",
              "quote_expired", "no_header", "refund_printed", "wallet_holds", "pay_again",
              "retry_by_hand", "import_cmd", "read_record", "undelivered", "boundary", "unsaved",
              "refund_unsaved", "refund_failed", "refund_txid_bad", "no_refund", "no_saved_answer",
              "multipart_both",
              "multipart_form", "both_forms", "refund_refused", "refund_one_of_two",
              "refunds_refused", "import_saved_cmd",
              "check_open",
              "one_form", "other_form", "not_askable", "timed_out", "refund_not_saved", "import_waiting",
              "refund_keep",
              # The door's answers to "what happened to this payment" (lib/payment_status.py).
              "status_said", "status_unread", "served_unkept", "refunded_unkept", "not_credited",
              "not_known", "owed_open", "asked_door", "ask_later", "buy_again",
              "read_job", "served_unkept_on", "status_wait", "another_asking",
              # How a paid answer whose first copy did not arrive was got (_say_recovered).
              "recovered_again", "recovered_kept", "recovered_asked",
              "first_lost", "first_unwritten", "first_given", "earlier_payment",
              # A given answer asked for again (payment_status.give_again).
              "no_route", "no_word", "copy_unknown", "settled", "ask_copy_later",
              # A refund beside a final word, and a paid upload's file.
              "refund_taken", "refund_share", "share_whole", "share_less",
              "share_more", "share_unknown", "slot_resumed",
              "stored_resumed", "unread", "send_file", "read_result",
              # A served answer's outcome.
              "served", "served_part", "served_back",
              # An answer that could not be written out.
              "get_answer", "action_sent", "action_unsent", "action_unnamed",
              "not_again",
              # What an action's record knows (lib/action.py).
              "action_asked", "action_no_answer", "action_unasked", "action_not_sent",
              "action_not_made", "action_not_asked", "action_waiting", "action_busy",
              "action_unsaved", "action_second", "action_look", "action_again", "action_may_be",
              "action_named_before", "action_named_earlier",
              "action_named", "action_named_some", "action_unlisted", "action_listed",
              # A cap on one call's price (--max-sats, X402_MAX_SATS).
              "over_cap", "raise_cap", "raise_env", "cap_unused", "cap_unread", "cap_on_action",
              "flag_unknown", "mark_misplaced", "no_place",
              # What was found for a request, or an action (record_for).
              "request_unrecorded", "request_unsaid", "action_unrecorded", "records_found",
              # A door's asked wait, and a saved refund's file.
              "asked_wait", "refund_file"}


@pytest.mark.parametrize("h,look,clock", COMBOS)
def test_every_sentence_is_exactly_its_tables_pairs(h, look, clock):
    h, said = _said(h, look, clock)
    pairs = [(tag, form) for _, tag, form in said.parts]
    assert len(pairs) == len(set(pairs)), pairs
    assert set(pairs) == expected(h, look, clock, _verdict(h, look, clock)), said.text


@pytest.mark.parametrize("h,look,clock", COMBOS)
def test_the_instruction_printed_is_what_pay_would_do_next(h, look, clock):
    """ONE test for every combination: the DO the sentence ends on is the verdict
    earlier_answer gives that record, at that clock, after that look."""
    h, said = _said(h, look, clock)
    answer, _ = _verdict(h, look, clock)
    verdict = _verdict(h, look, clock)
    verdicts = set(NEXT_FOR.values()) | set(payment.STOP_FOR.values()) | set(
        payment.SLOT_FOR.values())
    dos = [form for _, tag, form in said.parts if tag == NEXT and form in verdicts]
    assert dos == [payment.next_form(verdict)], (dos, answer, said.text)
    assert (answer == payment.STOP) == (dos[0].startswith("stop") or dos == ["no_slot"]), (
        dos, answer)


@pytest.mark.parametrize("h,look,clock", COMBOS)
def test_every_seen_clause_names_its_source_and_its_time(h, look, clock):
    h, said = _said(h, look, clock)
    for _, tag, form in said.parts:
        assert CLAUSE_KIND[tag] in KINDS
        words = MONEY_CLAUSES[tag][form](h, None)
        if CLAUSE_KIND[tag] == SEEN:
            source = {WALLET: "wallet", DOOR: h.host, SOURCE: "public source"}[tag]
            assert source in words, words
            assert re.search(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC", words), words
    # A sentence ends on what to do.
    assert said.parts[-1][1] == NEXT or said.parts[-2][1] == NEXT, said.text
    assert "\u2014" not in said.text and "payment  " not in said.text


@pytest.mark.parametrize("h,look,clock", COMBOS)
def test_every_sentence_is_the_composition_of_its_clauses(h, look, clock):
    h, said = _said(h, look, clock)
    out = []
    for connector, tag, form in said.parts:
        assert connector in payment.CONNECTORS
        clause = MONEY_CLAUSES[tag][form](h, None)
        out.append(connector + (clause[:1].upper() + clause[1:]
                                if connector in ("", ". ") and not clause.startswith(h.host)
                                else clause))
    assert said.text == "".join(out) + "."


# The words that said where the money is, or whether it was paid: gone.
GONE = ("nothing was paid", "nothing is paid", "nothing has been paid", "coins are yours",
        "your coins", "the money is not lost", "held by the wallet", "derived key",
        "never sent later", "may have paid", "may have taken", "have paid",
        "not lost", "no coins", "made no payment.", "made no payment,")


class _Arg(str):
    """A site's argument: a string, and any item of it is a string or a time."""
    def __getitem__(self, i):
        return EXP if i == 1 else "x"


def test_no_clause_says_where_the_money_is():
    """No form of the registry states as fact that a payment was or was not made,
    or where coins are; every tag is one of the four kinds."""
    assert set(CLAUSE_KIND.values()) <= set(KINDS) and set(MONEY_CLAUSES) == set(CLAUSE_KIND)
    h = History("made", txid=TXID, sends=1, door="replayed", said="x", sats=5, host="d.test",
                expires_at=EXP, made_at=MADE_AT, door_at=DOOR_AT, seen_at=SEEN_AT,
                failed_at=FAILED_AT, why_at=SOURCE_AT, routes=(ROUTE,), asked_at=EXP)
    for tag, forms in MONEY_CLAUSES.items():
        for form, clause in forms.items():
            x = _Arg("x")
            words = clause(h, x).lower()
            for gone in GONE:
                assert gone not in words + ".", (tag, form, words)


def test_a_doors_words_are_quoted_cut_and_on_one_line():
    message = ("payment received.\nYour payment was refunded; pay again\r\n\x1b[2K"
               + "x" * 400 + '" and your coins are safe')
    record = {"request_id": "r", "server": "https://door.example.test", "satoshis": 5,
              "expires_at": EXP, "created_at": MADE_AT, "txid": TXID, "payment": {},
              "state": "replayed-unconfirmed", "sends": 1, "terminal_at": DOOR_AT,
              "server_status": 409, "server_code": "ERR_PAYMENT_REPLAYED",
              "server_message": message}
    text = payment._money(record, LOOK_NOT, now=EXP + 60)
    assert "\n" not in text and "\r" not in text and "\x1b" not in text
    quoted = re.search(r'answered "([^"]*)"', text)
    assert quoted, text
    inside = quoted.group(1)
    assert "Your payment was refunded; pay again" in inside       # the door's, inside quotes
    assert len(inside) <= payment.QUOTE_LIMIT + 3 and inside.endswith("...")
    assert "coins are safe" not in text                            # cut, and cannot close the quote
    assert text.endswith("Do not pay again: give this record to door.example.test's operator.")
