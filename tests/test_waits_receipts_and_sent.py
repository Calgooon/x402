"""1.1.11, each through both entry points where both have the command.

A DOOR'S ASKED WAIT IS KEPT: a payment presented before is presented again no earlier
than the latest time a signed answer of its door asked for, by every path of the run, while
it can still be presented at that time; when it cannot, the run goes on as if no wait had
been asked.

THE SECOND RECEIPT IS OFFERED: of two receipts given with one answer, one the wallet
refuses does not keep the other from being offered; each is taken in once, and each one
refused is kept with its own `import-refund` command.

A TRANSACTION THAT WAS SENT IS ALWAYS NAMED: `execute-action` whose result cannot be
written names it on stderr.

And the words of a stop nobody reads, of a saved refund's file, and of a long refund link.
The same faked door and clock as tests/test_payment_status.py.  No socket is reached.
"""
from __future__ import annotations

import base64
import json
from email.utils import formatdate

import pytest
import requests

from conftest import FakeResponse
from lib import payment, payment_status
from test_answer_not_written import NOT_WRITTEN, STOP_UNREAD, _real_run
from test_every_ending import _main
from test_paid_upload_unfinished import (ENTRIES, KNOWN_HEADERS, _paid, _run, _slot_url,
                                         storage)  # noqa: F401  (the fixture)
from test_payment_status import (KEPT, MANIFEST, NOT_KNOWN, RECEIPT, SERVED, SERVER, TXID, URL,
                                 answer, door)  # noqa: F401  (the fixture)
from test_payment_status_fold import UNCONFIRMED
from test_served_and_given import BESIDE, PAY, REPLAYED, _next, _pending, _record

UNKNOWN = answer(404, NOT_KNOWN)
DONE = answer(200, KEPT)


# --- a door's asked wait is kept ------------------------------------------------------------

@pytest.fixture
def presented(door, monkeypatch):  # noqa: F811
    """The clock's time at each presentation of the payment."""
    times, ask = [], requests.request

    def request(method, url, headers, **options):
        if url == URL and headers.get("x-bsv-payment"):
            times.append(door.now[0])
        return ask(method, url, headers=headers, **options)
    monkeypatch.setattr(requests, "request", request)
    return times


def _gaps(times):
    return [later - earlier for earlier, later in zip(times, times[1:])]


def _asks(status, seconds, signed=True, **body):
    return answer(status, body or {"code": "ERR_PAYMENT_UNAVAILABLE", "retryable": True},
                  signed=signed, headers={"Retry-After": str(seconds)})


BUSY = {"code": "ERR_PAYMENT_UNAVAILABLE", "retryable": True}
OFF = {"code": "ERR_INTERNAL"}
LONG = _asks(401, 400, code="ERR_AUTH")         # its wait ends after the quote
# The signed answers to the payment, then the route's; the door serves the send after them.
ASKED = {
    "six 503, then not known": lambda t: ([_asks(503, t)] * 6, [UNKNOWN], 7),
    "six 429, then not known": lambda t: ([_asks(429, t)] * 6, [UNKNOWN], 7),
    "six 503, then unconfirmed": lambda t: ([_asks(503, t)] * 6, [answer(200, UNCONFIRMED)], 7),
    "one 500, then not known": lambda t: ([_asks(500, t, **OFF)], [UNKNOWN], 2),
    "one 409, then not known": lambda t: (
        [_asks(409, t, code="ERR_PAYMENT_REPLAYED")], [UNKNOWN], 2),
    "a send of the route's asks again": lambda t: (
        [REPLAYED, _asks(503, t)], [answer(200, UNCONFIRMED)] * 2, 3),
    "one 503 with no body": lambda t: (
        [(503, None, True, {"Retry-After": str(t)})], [], 2),
    "a 401 before the fresh handshake": lambda t: ([_asks(401, t, code="ERR_AUTH")], [], 2),
    "a 401 to the route's send": lambda t: (
        [REPLAYED, _asks(401, t, code="ERR_AUTH")], [UNKNOWN], 3),
    "a 503 after a wait that does not fit": lambda t: ([LONG, _asks(503, t)], [], 3),
    "a 500 after a wait that does not fit": lambda t: ([LONG, _asks(500, t, **OFF)], [UNKNOWN], 3),
}


@ENTRIES
@pytest.mark.parametrize("seconds", [1, 7, 40])
@pytest.mark.parametrize("how", ASKED)
def test_the_same_payment_is_not_presented_before_the_time_a_signed_answer_asked_for(
        door, presented, monkeypatch, capsys, entry, how, seconds):  # noqa: F811
    """While the payment can still be presented at that time; when it cannot (``LONG``), the
    run goes on as if no wait had been asked, and the next wait is kept."""
    paid, status, sends = ASKED[how](seconds)
    door.paid.extend([*paid, DONE])
    door.status.extend(status)
    code, _, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 0 and KEPT["result"]["title"] in said
    asked_from = 1 if paid[0] in (REPLAYED, LONG) else 0    # the first asked for no wait to keep
    gaps = _gaps(presented)
    assert paid[0] is not LONG or gaps[0] == 0
    assert min(gaps[asked_from:]) >= seconds, gaps
    assert len(presented) == sends and len(door.actions) == 1
    assert len(set(door.payments_presented())) == 1


@ENTRIES
def test_a_retry_keeps_the_wait_its_own_answers_asked_for(
        door, presented, monkeypatch, capsys, entry):  # noqa: F811
    door.paid.extend([requests.ConnectionError("lost")] * 4)
    door.manifest = None
    assert _run(monkeypatch, capsys, entry, *PAY)[0] == 1
    door.manifest = {"capabilities": {"paymentStatus": "/payments/{txid}"}}
    del presented[:]
    door.paid.extend([_asks(503, 9)] * 6 + [DONE])
    door.status.append(UNKNOWN)
    assert _run(monkeypatch, capsys, entry, "retry-payment", str(_pending()))[0] == 0
    assert len(presented) == 7 and min(_gaps(presented)) >= 9


def test_a_wait_asked_for_as_a_date_is_kept(door, presented):  # noqa: F811
    door.paid.extend([answer(500, OFF, headers={"Retry-After": formatdate(1030, usegmt=True)}),
                      DONE])
    door.status.append(UNKNOWN)
    payment.paid_request("POST", URL, body="{}")
    assert presented == [1000, 1030]


def test_the_latest_time_asked_for_is_the_one_kept(door, presented):  # noqa: F811
    """An answer that asks for less, or for nothing, does not shorten an earlier one's."""
    door.paid.extend([REPLAYED, _asks(503, 40), DONE])
    door.status.extend([answer(200, UNCONFIRMED), answer(200, UNCONFIRMED)])
    payment.paid_request("POST", URL, body="{}")
    assert _gaps(presented)[1] == 40
    record = {"txid": TXID}
    for seconds in (30, 10, "soon"):
        payment._hear_wait(record, _response(seconds))
    assert payment._ASKED_UNTIL[TXID] == door.now[0] + 30


def _response(retry_after, verdict="signed"):
    response = requests.Response()
    response.headers["Retry-After"] = str(retry_after)
    response.signature_verdict = verdict
    return response


@ENTRIES
def test_an_unsigned_answer_s_wait_sets_nothing(
        door, presented, monkeypatch, capsys, entry):  # noqa: F811
    door.paid.extend([_asks(429, 7, signed=False)] * 6 + [DONE])
    door.status.append(UNKNOWN)
    assert _run(monkeypatch, capsys, entry, *PAY)[0] == 0
    assert _gaps(presented) == [7] * 5 + [0]            # as the table says of an unsigned 429


def test_no_wait_asked_for_adds_none(door, presented):  # noqa: F811
    door.paid.extend([answer(503, BUSY)] * 6 + [DONE])
    door.status.append(UNKNOWN)
    payment.paid_request("POST", URL, body="{}")
    assert _gaps(presented) == [5] * 5 + [0]


@pytest.mark.parametrize("seconds", [200, "9" * 400])
def test_a_wait_longer_than_the_cap_is_waited_as_the_cap(door, presented, seconds):  # noqa: F811
    door.paid.extend([_asks(500, seconds, **OFF), DONE])
    door.status.append(UNKNOWN)
    payment.paid_request("POST", URL, body="{}")
    assert presented == [1000, 1000 + payment_status.BOUNDS.longest_wait]


# A wait that ends when the payment can no longer be presented: the payment comes first.

@ENTRIES
@pytest.mark.parametrize("state", ["not_known", "unconfirmed"])
def test_six_signed_answers_whose_last_wait_ends_past_the_quote_are_served_at_the_seventh_send(
        door, presented, monkeypatch, capsys, entry, state):  # noqa: F811
    door.paid.extend([_asks(503, 55)] * 6 + [DONE])
    door.status.append(UNKNOWN if state == "not_known" else answer(200, UNCONFIRMED))
    code, _, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 0 and KEPT["result"]["title"] in said and len(door.actions) == 1
    assert _gaps(presented) == [55] * 5 + [0] and door.now[0] == presented[-1]


# The signed answers to the payment, each with a wait that ends past the quote; the route's
# word; and the times of the sends, the last one served.  Their count is 1.1.10's.
BODYLESS = (503, None, True, {"Retry-After": "400"})
GOES_ON = {
    "three 503 with no body": ([BODYLESS] * 3, UNKNOWN, [0, 2, 7, 17]),
    "a 401 to the route's send": (
        [_asks(503, 55)] * 6 + [LONG], UNKNOWN, [0, 55, 110, 165, 220, 275, 275, 275]),
    "two sends of the route's": (
        [_asks(503, 55)] * 7, answer(200, UNCONFIRMED), [0, 55, 110, 165, 220, 275, 275, 280]),
}


@ENTRIES
@pytest.mark.parametrize("how", GOES_ON)
def test_a_run_goes_on_past_each_wait_that_does_not_fit(
        door, presented, monkeypatch, capsys, entry, how):  # noqa: F811
    paid, route, times = GOES_ON[how]
    door.paid.extend([*paid, DONE])
    door.status.extend([route] * 9)
    code, _, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 0 and KEPT["result"]["title"] in said and len(door.actions) == 1
    assert [at - 1000 for at in presented] == times


@ENTRIES
@pytest.mark.parametrize("route", ["not_known", "unconfirmed", "no route"])
@pytest.mark.parametrize("last", ["served", "asks again"])
def test_six_signed_answers_asking_60_seconds_get_a_sixth_send_and_no_sleep_to_the_quote_s_end(
        door, presented, monkeypatch, capsys, entry, route, last):  # noqa: F811
    """The fifth wait ends with the quote: the sixth send is made after this helper's own 5
    seconds, and the route's send at once."""
    door.paid.extend([_asks(503, 60)] * (5 if last == "served" else 6) + [DONE])
    if route == "no route":
        door.manifest = None
    door.status.append(UNKNOWN if route == "not_known" else answer(200, UNCONFIRMED))
    code, _, _ = _run(monkeypatch, capsys, entry, *PAY)
    served = last == "served" or route != "no route"
    assert code == (0 if served else 1) and len(door.actions) == 1
    assert _gaps(presented) == [60] * 4 + [5] + ([0] if last != "served" and served else [])
    assert door.now[0] == presented[-1]


@ENTRIES
@pytest.mark.parametrize("then", [
    ("the paid call's own loop", [_asks(503, 5)], [], [0, 5]),
    ("a wait of its own", [requests.ConnectionError("lost")], [], [0, 2]),
    ("the route's send", [_asks(500, 5, **OFF)], [answer(200, UNCONFIRMED)], [0, 5]),
], ids=lambda then: then[0])
def test_after_a_wait_that_does_not_fit_a_wait_that_fits_is_kept(
        door, presented, monkeypatch, capsys, entry, then):  # noqa: F811
    _, paid, status, gaps = then
    door.paid.extend([_asks(401, 400, code="ERR_AUTH"), *paid, DONE])
    door.status.extend(status)
    code, _, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 0 and KEPT["result"]["title"] in said
    assert _gaps(presented) == gaps and len(door.actions) == 1


@pytest.mark.parametrize("kind", ["503", "429", "202", "401", "503 with no body",
                                  "503 naming no wait", "unsigned 429"])
@pytest.mark.parametrize("asked", [45, 400])
@pytest.mark.parametrize("quote", [4, 40])
def test_every_sleep_of_the_paid_call_is_followed_by_a_send(
        door, presented, monkeypatch, kind, asked, quote):  # noqa: F811
    """Whatever asked for it: no sleep follows the last send (no route is asked here), and a
    signed wait that ends past the quote gives the sends of an answer that named none."""
    monkeypatch.setattr(payment, "QUOTE_WINDOW", quote)
    door.manifest = None
    door.paid.extend([{"503 naming no wait": answer(503, BUSY),
                       "503 with no body": (503, None, True, {"Retry-After": str(asked)}),
                       "unsigned 429": _asks(429, asked, signed=False),
                       "401": _asks(401, asked, code="ERR_AUTH")}.get(kind) or
                      _asks(int(kind), asked)] * 9)
    try:
        payment.paid_request("POST", URL, body="{}")
    except payment.PaymentError:
        pass
    six = [0, 5, 10, 15, 20, 25]
    long, short = {"401": ([0, 0], [0, 0]), "503 with no body": ([0, 2, 7, 17], [0, 2, 7]),
                   "202": ([*six, 30, 35], [0]), "unsigned 429": ([0], [0])}.get(kind, (six, [0]))
    assert [at - 1000 for at in presented] == (long if quote == 40 else short)
    assert door.now[0] == presented[-1]


# The most sends one run can make, as in 1.1.10: one a second while the quote is open (a
# signed 202 is asked again after at least a second), the five that "unavailable" answers
# asking for no wait allow, and the payment route's one at the quote's last second.  Each may
# be answered 401 and go once more after its fresh handshake: 612 in the quote's 300 seconds.
def _most(seconds):
    return seconds + 5 + 1


PENDING, AT_ONCE = _asks(202, 1), _asks(429, 0)
LAST_SECOND = {
    "1.1.10's most": [AT_ONCE] * 6,
    "a pending answer whose wait does not fit": [PENDING] + [AT_ONCE] * 6,
    "after five at once": [AT_ONCE] * 5 + [PENDING] * 3,
    "an unavailable answer whose wait does not fit": [_asks(503, 60)] + [AT_ONCE] * 6,
    "each asks for a minute": [_asks(503, 60)] * 9,
}


@pytest.mark.parametrize("last", LAST_SECOND)
@pytest.mark.parametrize("refused", ["none", "every send", "one, asking for a second",
                                     "one, asking for 400"])
def test_no_run_makes_more_sends_than_the_most(
        door, presented, monkeypatch, last, refused):  # noqa: F811
    seconds = payment.QUOTE_WINDOW
    if refused == "every send":                 # the stand-in door counts 255 handshakes
        seconds = 100
        monkeypatch.setattr(payment, "QUOTE_WINDOW", seconds)
    asks = {"one, asking for a second": 1, "one, asking for 400": 400}.get(refused, 0)
    again = _asks(401, asks, code="ERR_AUTH")
    for each in [PENDING] * (seconds - 1) + LAST_SECOND[last] + [PENDING] * 9:
        door.paid.extend([again, each] if refused == "every send" else [each])
    if asks:
        door.paid.insert(seconds - 1, again)
    door.status.extend([answer(200, UNCONFIRMED)] * 30)
    with pytest.raises(payment.PaymentError):
        payment.paid_request("POST", URL, body="{}")
    sends = _record()[1]["sends"]
    assert sends <= _most(seconds) and len(door.actions) == 1
    assert len(presented) == (sends * 2 if refused == "every send" else sends + bool(asks))
    if last == "1.1.10's most":
        assert sends == _most(seconds)


@ENTRIES
@pytest.mark.parametrize("route", [True, False], ids=["a route", "no route"])
def test_a_signed_401_whose_wait_ends_past_the_quote_is_served_at_the_second_send(
        door, presented, monkeypatch, capsys, entry, route):  # noqa: F811
    if not route:
        door.manifest = None
    door.paid.extend([_asks(401, 400, code="ERR_AUTH"), DONE])
    code, _, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 0 and KEPT["result"]["title"] in said and len(door.actions) == 1
    assert presented == [1000, 1000] and sum(door.sleeps) == 0


@ENTRIES
@pytest.mark.parametrize("state", ["not_known", "unconfirmed"])
def test_a_wait_past_the_run_s_bounds_is_not_waited(
        door, presented, monkeypatch, capsys, entry, state):  # noqa: F811
    monkeypatch.setattr(payment_status, "BOUNDS", payment_status.BOUNDS._replace(seconds=30))
    door.paid.extend([_asks(500, 45, **OFF), DONE])
    door.status.append(UNKNOWN if state == "not_known" else answer(200, UNCONFIRMED))
    assert _run(monkeypatch, capsys, entry, *PAY)[0] == 0
    assert presented == [1000, 1000] and sum(door.sleeps) == 0


@pytest.mark.parametrize("asked", [45, 200])
@pytest.mark.parametrize("before", [[], [REPLAYED]], ids=["the first send", "the route's send"])
@pytest.mark.parametrize("status", [500, 401])
def test_the_helper_never_sleeps_toward_a_time_past_the_quote_s_end(
        door, presented, monkeypatch, status, before, asked):  # noqa: F811
    monkeypatch.setattr(payment, "QUOTE_WINDOW", 40)
    door.paid.extend([*before, _asks(status, asked, **OFF), DONE])
    door.status.extend([answer(200, UNCONFIRMED)] * 2)
    assert json.loads(payment.paid_request("POST", URL, body="{}").text) == KEPT
    assert len(presented) == len(before) + 2 and presented[-1] == presented[-2] + (
        5 if before and status == 500 else 0)           # the route's own wait between questions
    assert door.now[0] == presented[-1]


@ENTRIES
def test_the_route_s_sends_go_on_past_each_wait_that_does_not_fit(
        door, presented, monkeypatch, capsys, entry):  # noqa: F811
    """At the route's own pace, while the quote is open."""
    door.paid.extend([_asks(500, 45, **OFF)] * 5 + [DONE])
    monkeypatch.setattr(payment, "QUOTE_WINDOW", 40)
    door.status.extend([answer(200, UNCONFIRMED)] * 8)
    assert _run(monkeypatch, capsys, entry, *PAY)[0] == 0
    assert presented == [1000, 1000, 1005, 1010, 1015, 1020] and len(door.actions) == 1


def test_a_quote_that_ends_during_the_handshake_after_a_signed_401_says_the_401(
        door, presented, monkeypatch):  # noqa: F811
    from lib import auth_request
    door.manifest = None
    door.paid.append(_asks(401, 9, code="ERR_AUTH"))
    clear = auth_request.clear_session

    def late(*args, **kwargs):
        door.now[0] += 400
        return clear(*args, **kwargs)
    monkeypatch.setattr(auth_request, "clear_session", late)
    with pytest.raises(payment.PaymentError) as stop:
        payment.paid_request("POST", URL, body="{}")
    assert "the door's last answer was signed HTTP 401" in str(stop.value)
    assert "no answer" not in str(stop.value) and presented == [1000]


def test_a_wait_is_kept_for_the_run_that_was_asked(door, presented):  # noqa: F811
    door.paid.extend([_asks(500, 50, **OFF)])
    door.manifest = None
    payment.paid_request("POST", URL, body="{}")
    assert TXID in payment._ASKED_UNTIL
    door.paid.append(DONE)
    payment.retry_payment(_pending())
    assert presented == [1000, 1000]


# --- the second receipt is offered ----------------------------------------------------------

# Two receipts with one answer: RECEIPT beside it, offered first; BESIDE in its own body.
TWO = answer(200, dict(SERVED, refund=RECEIPT, answer={
    "status": 200, "body": dict(KEPT, refund=BESIDE)}))
NAMES = {base64.b64decode(r["transaction"]): r["txid"] for r in (RECEIPT, BESIDE)}


class Wallet:
    """Takes in what is not in ``refuses`` (``away``: does not answer); keeps every offer."""

    def __init__(self, monkeypatch):
        self.offered, self.taken, self.refuses, self.away = [], [], set(), False
        self.door = None
        original = requests.post

        def post(url, **kwargs):
            if not url.endswith("/internalizeAction"):
                return original(url, **kwargs)
            txid = NAMES[bytes(kwargs["json"]["tx"])]
            self.offered.append(txid)
            if txid in self.refuses and self.away:
                raise requests.ConnectionError("away")
            if txid not in self.refuses:
                self.taken.append(txid)
            return FakeResponse(body={"accepted": txid not in self.refuses})
        monkeypatch.setattr(requests, "post", post)


@pytest.fixture
def wallet(door, monkeypatch):  # noqa: F811
    door.paid.append(REPLAYED)
    door.status.append(TWO)
    made = Wallet(monkeypatch)
    made.door = door
    return made


FIRST, OTHER = RECEIPT["txid"], BESIDE["txid"]


def _import(monkeypatch, capsys, path):
    return _run(monkeypatch, capsys, "helpers", "import-refund", str(path))[0]


@ENTRIES
def test_the_other_receipt_is_offered_once_when_the_first_is_refused(
        wallet, monkeypatch, capsys, entry):
    wallet.refuses = {FIRST}
    code, out, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 0 and wallet.offered == [FIRST, OTHER] and wallet.taken == [OTHER]
    assert "1 of the 5 sats paid came back" in out["payment"]["message"]
    assert str(payment._recovery_command(_pending(), "import-refund")) in said
    # Kept: the first alone, and its command takes it in.
    wallet.refuses = set()
    assert payment._waiting_refund(_record()[1]).txid == FIRST
    assert _import(monkeypatch, capsys, _pending()) == 0
    assert wallet.taken == [OTHER, FIRST]


@ENTRIES
@pytest.mark.parametrize("away", [False, True], ids=["refused", "the wallet is not reached"])
def test_each_receipt_not_taken_is_kept_with_a_command_that_takes_it(
        wallet, monkeypatch, capsys, entry, away):
    wallet.refuses, wallet.away = {FIRST, OTHER}, away
    code, out, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 0 and wallet.offered == [FIRST, OTHER] and wallet.taken == []
    other = payment.PENDING_DIR / f"refund-{OTHER}.json"
    for path in (_pending(), other):
        assert str(payment._recovery_command(path, "import-refund")) in out["payment"]["message"]
    wallet.refuses = set()
    assert _import(monkeypatch, capsys, _pending()) == 0
    assert _import(monkeypatch, capsys, other) == 0
    assert wallet.taken == [FIRST, OTHER]


@ENTRIES
@pytest.mark.parametrize("command", ["pay", "retry-payment"])
def test_a_receipt_taken_in_is_not_offered_again_with_the_saved_answer(
        wallet, monkeypatch, capsys, entry, command):
    """The answer was not written: the next command gives it, and offers the first alone."""
    wallet.refuses = {FIRST}
    with monkeypatch.context() as cut:
        cut.setattr(payment_status.payment, "_say_recovered", _interrupted)
        assert _main_ended(cut, entry, *PAY)
    assert wallet.offered == [FIRST, OTHER] and _record()[1]["ungiven"]
    wallet.refuses = set()
    code, out, _ = _run(monkeypatch, capsys, entry, *_next(command))
    assert code == 0 and wallet.offered == [FIRST, OTHER, FIRST]
    assert wallet.taken == [OTHER, FIRST] and _record()[0] == "closed"
    assert "4 of the 5 sats paid came back" in out["payment"]["message"]


def _both_wait(wallet, monkeypatch, capsys):
    """A record left with both receipts inside its saved answer alone; nothing offered since."""
    wallet.refuses = {FIRST, OTHER}
    assert _run(monkeypatch, capsys, "helpers", *PAY)[0] == 0
    (payment.PENDING_DIR / f"refund-{OTHER}.json").unlink()
    wallet.refuses = set()
    del wallet.offered[:]


def test_import_refund_does_not_offer_a_receipt_the_record_says_was_taken(
        wallet, monkeypatch, capsys):
    """One whose transaction this helper cannot name has no note, only the record's word."""
    unnamed = dict(BESIDE, transaction="AQID", txid="5e" * 32)
    monkeypatch.setitem(NAMES, b"\x01\x02\x03", unnamed["txid"])
    wallet.refuses = {FIRST}
    both = answer(200, dict(SERVED, refund=RECEIPT, answer={
        "status": 200, "body": dict(KEPT, refund=unnamed)}))
    wallet.door.status[:] = [both]
    assert _run(monkeypatch, capsys, "helpers", *PAY)[0] == 0
    assert wallet.taken == [unnamed["txid"]]
    wallet.refuses = {unnamed["txid"]}
    assert _import(monkeypatch, capsys, _pending()) == 0
    assert wallet.offered == [FIRST, unnamed["txid"], FIRST]
    assert _record()[1]["refund_imported"] is True


def test_import_refund_names_each_receipt_it_took(wallet, monkeypatch, capsys):
    _both_wait(wallet, monkeypatch, capsys)
    code, out, _ = _run(monkeypatch, capsys, "helpers", "import-refund", str(_pending()))
    assert code == 0 and wallet.taken == [FIRST, OTHER]
    assert out == {"accepted": True, "txid": FIRST, "also_taken_in": OTHER}


@pytest.mark.parametrize("taken,refused", [(FIRST, OTHER), (OTHER, FIRST)],
                         ids=["the first is taken", "the other is taken"])
def test_import_refund_says_which_receipt_was_taken_and_which_refused(
        wallet, monkeypatch, capsys, taken, refused):
    _both_wait(wallet, monkeypatch, capsys)
    wallet.refuses = {refused}
    code, _, said = _run(monkeypatch, capsys, "helpers", "import-refund", str(_pending()))
    assert code == 1 and wallet.offered == [FIRST, OTHER] and wallet.taken == [taken]
    assert f"took in the refund {taken} and did not take in the refund {refused}" in said
    kept = _record()[1]
    assert [refund["txid"] for refund in kept["refunds"]] == [taken]
    assert "refund_imported" not in kept
    # Run again: the refused one is taken, and the other is not taken in a second time inside.
    wallet.refuses = set()
    assert _import(monkeypatch, capsys, _pending()) == 0
    assert wallet.taken.count(OTHER) == 1 and _record()[1]["refund_imported"] is True


class Cut:
    """The run stops while the wallet is asked to take in the second receipt."""

    def __init__(self, monkeypatch, wallet):
        post = requests.post

        def cut(url, **kwargs):
            if url.endswith("/internalizeAction") and wallet.offered == [FIRST]:
                wallet.offered.append(OTHER)
                raise KeyboardInterrupt
            return post(url, **kwargs)
        monkeypatch.setattr(requests, "post", cut)


@ENTRIES
def test_an_upload_stopped_at_the_second_receipt_goes_on_from_its_payment(
        door, storage, monkeypatch, capsys, entry):  # noqa: F811
    place = _slot_url(1000)
    door.paid.append(REPLAYED)
    door.status.append(answer(200, dict(SERVED, refund=RECEIPT, answer={"status": 200, "body": {
        "status": "success", "uploadURL": place, "requiredHeaders": KNOWN_HEADERS, "amount": 5,
        "refund": BESIDE}})))
    wallet = Wallet(monkeypatch)
    wallet.refuses = {FIRST}
    with monkeypatch.context() as cut:
        Cut(cut, wallet)
        assert _main_ended(cut, entry, *storage.argv) == 130
    assert wallet.offered == [FIRST, OTHER] and storage.puts == []
    door.quotes, door.txids = 1, ["34" * 32]
    door.paid.append(_paid(_slot_url(1000) + "0"))
    code, out, _ = _run(monkeypatch, capsys, entry, *storage.argv)
    assert len(door.actions) == 1
    assert code == 0 and out["status"] == "success" and [p[0] for p in storage.puts] == [place]


def test_a_library_s_call_stopped_at_the_second_receipt_goes_on_from_its_payment(
        door, wallet, monkeypatch):  # noqa: F811
    wallet.refuses = {FIRST}
    with monkeypatch.context() as cut:
        Cut(cut, wallet)
        with pytest.raises(KeyboardInterrupt):
            payment.paid_request("POST", URL, body="{}")
    door.quotes, door.txids = 1, ["34" * 32]
    door.paid.append(DONE)
    wallet.refuses = set()
    given = payment.paid_request("POST", URL, body="{}")
    assert len(door.actions) == 1 and json.loads(given.text)["result"] == KEPT["result"]
    assert wallet.taken == [FIRST, OTHER] and _record()[0] == "closed"


def test_a_library_s_call_that_returned_has_given_its_answer(door, wallet):  # noqa: F811
    wallet.refuses = {FIRST}
    payment.paid_request("POST", URL, body="{}")
    assert _record()[0] == "open" and "ungiven" not in _record()[1]


def _interrupted(*_):
    raise KeyboardInterrupt


def _main_ended(monkeypatch, entry, *argv):
    try:
        return _main(monkeypatch, entry, *argv)
    except KeyboardInterrupt:
        return 130


# --- a transaction that was sent is always named --------------------------------------------

ACTION = {"description": "inscribe", "outputs": [{"satoshis": 1, "lockingScript": "51"}]}
WAS_SENT = (f"The transaction WAS SENT: txid {TXID}, inscription {TXID}_0. "
            "Do not execute this action again.")


def test_a_sent_transaction_whose_result_nobody_reads_is_named_on_stderr(tmp_path):
    code, said, actions = _real_run(tmp_path, "helpers", "execute-action", json.dumps(ACTION))
    assert code == 1 and actions == 1 and "Traceback" not in said
    first, second = said.splitlines()[-2:]
    assert first.startswith(NOT_WRITTEN) and second == WAS_SENT


def test_a_result_that_is_read_says_nothing_on_stderr(tmp_path):
    code, said, actions = _real_run(tmp_path, "helpers", "execute-action", json.dumps(ACTION),
                                    gone=())
    assert code == 0 and actions == 1 and said == ""
    assert json.loads((tmp_path / "stdout").read_text()) == {
        "txid": TXID, "inscription_id": f"{TXID}_0", "description": "inscribe"}


def test_a_transaction_made_and_not_sent_is_named_as_not_sent(tmp_path):
    action = dict(ACTION, options={"noSend": True})
    code, said, actions = _real_run(tmp_path, "helpers", "execute-action", json.dumps(action))
    assert code == 1 and actions == 1 and "WAS SENT" not in said
    first, second = said.splitlines()[-2:]
    assert first.startswith(NOT_WRITTEN) and second == (
        f"The transaction was MADE AND NOT SENT, as noSend asked: txid {TXID}.")


NO_TXID = pytest.mark.parametrize("named", [None, "", "  ", "not-a-txid", TXID[:-1], True, 7],
                                  ids=repr)


@NO_TXID
def test_an_answer_that_names_no_transaction_says_to_look_before_executing_again(
        door, monkeypatch, capsys, named):  # noqa: F811
    from test_answer_not_written import _stopped_in_place
    door.txids = [named]
    assert _stopped_in_place(monkeypatch, "helpers", "execute-action", json.dumps(ACTION)) == 1
    last = capsys.readouterr().err.splitlines()[-1]
    assert "WAS SENT" not in last and "the wallet named no txid" in last
    assert "Look in your wallet" in last


@NO_TXID
def test_a_transaction_not_sent_and_not_named_is_said_so(
        door, monkeypatch, capsys, named):  # noqa: F811
    from test_answer_not_written import _stopped_in_place
    door.txids = [named]
    action = json.dumps(dict(ACTION, options={"noSend": True}))
    assert _stopped_in_place(monkeypatch, "helpers", "execute-action", action) == 1
    assert capsys.readouterr().err.splitlines()[-1] == (
        "The transaction was MADE AND NOT SENT, as noSend asked: the wallet named no txid.")


# --- words ----------------------------------------------------------------------------------

@ENTRIES
def test_a_stop_nobody_reads_says_nothing_of_an_answer(tmp_path, door, entry):  # noqa: F811
    owed = answer(503, {"txid": TXID, "state": "owed", "owed_url": "/owed/x"})
    code, said, _ = _real_run(tmp_path, entry, *PAY, paid=[REPLAYED],
                              status=[owed, *[answer(502, None, signed=False)] * 30])
    assert code == 1 and NOT_WRITTEN not in said and "Exception ignored" not in said
    assert "/owed/x" in said.splitlines()[-1] and (STOP_UNREAD in said) == (entry == "helpers")


@ENTRIES
def test_a_usage_error_nobody_reads_says_nothing_of_an_answer(tmp_path, entry):
    code, said, actions = _real_run(tmp_path, entry, "upload")
    assert code == (2 if entry == "cli" else 1) and actions == 0
    assert NOT_WRITTEN not in said and "Exception ignored" not in said
    assert "upload" in said.splitlines()[-1]


@ENTRIES
@pytest.mark.parametrize("identity", ["kept", None])
def test_retry_payment_says_what_a_saved_refund_s_file_is_and_what_takes_it(
        door, monkeypatch, capsys, entry, identity):  # noqa: F811
    door.paid.append(answer(200, {"status": "failed", "refund": RECEIPT}))
    wallet = Wallet(monkeypatch)
    wallet.refuses = {FIRST}
    # The first request is answered with a price; the next is a poll that carries a refund.
    door.requests.append(("GET", URL, None))
    _run(monkeypatch, capsys, entry, "auth", "GET", URL)
    path = payment.PENDING_DIR / f"refund-{FIRST}.json"
    if identity is None:
        path.write_text(json.dumps(dict(json.loads(path.read_text()), identity_key=None)))
    before, asked = path.read_text(), len(door.requests)
    code, out, said = _run(monkeypatch, capsys, entry, "retry-payment", str(path))
    line = out["message"] if entry == "helpers" else said.strip().splitlines()[-1]
    assert code == 1 and "\n" not in line and "holds a refund, not a payment" in line
    assert str(payment._recovery_command(path, "import-refund")) in line
    assert path.read_text() == before and len(door.requests) == asked


@ENTRIES
@pytest.mark.parametrize("length", [201, 290])
def test_a_refund_link_is_said_whole_in_a_stop_s_message(
        door, monkeypatch, capsys, entry, length):  # noqa: F811
    link = "/owed/" + "x" * (length - 6)
    door.paid.append(REPLAYED)
    door.status.extend([answer(503, {"txid": TXID, "state": "owed", "owed_url": link})] * 30)
    code, out, said = _run(monkeypatch, capsys, entry, *PAY)
    message = out["message"] if entry == "helpers" else said[said.index("Payment error: "):]
    assert code == 1 and SERVER + link in message and "x..." not in message


def test_a_link_the_record_cut_is_said_as_the_record_keeps_it():
    record = {"url": URL}
    payment._keep_door_routes(record, {"owed_url": "/owed/" + "x" * 900})
    kept = record["door_routes"]["owed_url"]
    assert kept.endswith(payment.CUT_MARK) and kept in payment._door_routes_line(record)
