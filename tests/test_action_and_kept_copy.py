"""1.1.12: an action is asked of the wallet once, and a paid answer can be asked for again.

ONE ACTION, ONE REQUEST: `execute-action` writes the action's record before the wallet is
asked, waits as long as `pay` gives a person to approve, says each ending as it is known, and
run again asks nothing while the record is open or says the transaction was sent; only
``--again`` asks anew.  A wallet's error is NOT SENT only when it names no transaction and the
wallet's own list shows none for this action.  ``ENDINGS`` is the table: every ending, its words, its exit code, its
record, and what a second run does.

THE KEPT COPY: `retry-payment` on a closed, delivered record asks the door's payment route for
the answer.  It pays nothing, presents nothing and leaves the record as it is.

And three sentences.  The same faked door and wallet as tests/test_payment_status.py.  No
socket is reached.
"""
from __future__ import annotations

import hashlib
import json

import pytest
import requests

from conftest import FakeResponse
from lib import metanet, payment
from test_answer_not_written import _real_run, _stopped_in_place
from test_paid_upload_unfinished import (ENTRIES, _closed_path, _paid, _run,
                                         storage)  # noqa: F401  (the fixture)
from test_payment_status import (JOB, KEPT, NOT_KNOWN, POLL, RECEIPT, SERVED, TXID, URL, answer,
                                 door)  # noqa: F401  (the fixture)
from test_served_and_given import BESIDE, PAY, REPLAYED, _next, _pending, _record
from test_waits_receipts_and_sent import FIRST, OTHER, TWO, Wallet, _both_wait, wallet  # noqa: F401

ACTION = {"description": "inscribe", "outputs": [{"satoshis": 1, "lockingScript": "51"}]}
NO_SEND = dict(ACTION, options={"noSend": True})
SECOND, OTHER_TXID = "34" * 32, "78" * 32


class Asked:
    """The wallet's createAction: ``how`` it ends, ``after`` how many seconds.  An answer
    later than the helper waits is a timeout there, and the transaction is sent all the same.
    ``listed``: the actions its listActions shows (None: it answers an error), or what
    gives them from the script the wallet was asked to pay.  ``turn(look, rows, limit)`` is
    called before each look is answered: it may change the rows, or give the answer."""

    def __init__(self, monkeypatch):
        self.how, self.after = {"txid": TXID}, 0
        self.waits, self.sent, self.disk, self.listed, self.bodies = [], 0, [], [], []
        self.looks, self.turn = 0, None
        post = requests.post

        def asked(url, **kwargs):
            if url.endswith("/listActions"):
                if self.listed is None:
                    return FakeResponse(400, {"message": "not now"})
                at, listed = kwargs["json"].get("offset", 0), self.listed
                if callable(listed):
                    listed = listed(self.bodies[0]["outputs"][0]["lockingScript"])
                self.looks += 1
                limit = kwargs["json"]["limit"]
                given = self.turn(self.looks, listed, limit) if self.turn else None
                if isinstance(given, FakeResponse):
                    return given
                return FakeResponse(body={"totalActions": len(listed), "actions":
                                          listed[at:at + limit], **(given or {})})
            if not url.endswith("/createAction"):
                return post(url, **kwargs)
            self.waits.append(kwargs["timeout"])
            self.bodies.append(kwargs["json"])
            self.disk.append([json.loads(f.read_text()) for f in _files("pending")])
            if isinstance(self.how, BaseException):
                raise self.how
            self.sent += 1
            if self.after > kwargs["timeout"]:
                raise requests.ReadTimeout("no answer in time")
            return self.how if isinstance(self.how, FakeResponse) else FakeResponse(body=self.how)
        monkeypatch.setattr(requests, "post", asked)


def _files(folder):
    return sorted((payment.PENDING_DIR.parent / folder).glob("action-*.json"))


def _state():
    """(folder, state) of the action's record: the open one when there is one."""
    for folder in ("pending", "closed"):
        for file in _files(folder):
            return folder, json.loads(file.read_text())["state"]
    return None


@pytest.fixture
def asked(door, monkeypatch):  # noqa: F811
    return Asked(monkeypatch)


def _execute(monkeypatch, capsys, action=ACTION, *flags):
    return _run(monkeypatch, capsys, "helpers", "execute-action", json.dumps(action), *flags)


# --- one action, one request ------------------------------------------------------------------

def test_a_second_run_of_an_action_does_not_ask_the_wallet(asked, monkeypatch, capsys):
    asked.after = 400                           # the user approves after the helper's wait
    assert _execute(monkeypatch, capsys)[0] == 1
    code, out, _ = _execute(monkeypatch, capsys)
    assert code == 1 and len(asked.waits) == 1 and asked.sent == 1
    assert "MAY STILL BE SENT" in out["message"]


def test_an_approval_inside_five_minutes_is_waited_for(asked, monkeypatch, capsys):
    asked.after = 200
    code, out, _ = _execute(monkeypatch, capsys)
    assert code == 0 and out["txid"] == TXID and asked.waits == [300]


REFUSED = FakeResponse(400, {"message": "User denied the request"})
OPEN, SENT = ("pending", "action-asked"), ("closed", "action-sent")
MADE, NOT_SENT = ("closed", "action-made"), ("closed", "action-not-sent")
UNKNOWN = ["MAY STILL BE SENT", "Reject any request for it still open in your wallet",
           "Look in your wallet for the transaction", '"inscribe"', "Do not execute this action again"]
UNMADE = ["MAY STILL BE MADE", *UNKNOWN[1:]]
WAS_SENT = [f"The transaction WAS SENT: txid {TXID}, inscription {TXID}_0",
            "Do not execute this action again"]
WAS_MADE = [f"MADE AND NOT SENT, as noSend asked: txid {TXID}", "Do not execute this action again"]
REFUSAL = ["The transaction was NOT SENT", "User denied the request"]
UNREACHED = ["The transaction was NOT SENT", "never got the request"]
REVIEW = {"isError": True, "code": 5, "name": "WERR_REVIEW_ACTIONS", "txid": SECOND,
          "sendWithResults": [{"txid": SECOND, "status": "sending"}],
          "reviewActionResults": [{"txid": SECOND, "status": "serviceError"}]}
NAMED_TXID = f"has named txid {SECOND}"


def _listed(action=ACTION, **changed):
    """``action`` as the wallet lists it, beside its own change."""
    own = [{"outputIndex": i, "satoshis": o["satoshis"], "lockingScript": o["lockingScript"]}
           for i, o in enumerate(action["outputs"])]
    return {"txid": SECOND, "status": "sending", "description": action["description"],
            "outputs": [{"outputIndex": 9, "satoshis": 77, "lockingScript": "76a9"}, *own],
            **changed}


LATE = requests.ReadTimeout("late")
DROPPED = requests.ConnectionError("reset")
AWAY = requests.ConnectTimeout("away")
AGAIN = "on the user's word only, add --again"
SHOWN = [*UNKNOWN, AGAIN, "User denied the request", f"lists an action with this description and these "
         f"outputs (txid {SECOND}, status sending"]
# What the wallet's own list shows after the error: nothing, but in these.
LISTS = {"an error, and the action in the list": [_listed()],
         "an error in a 200, and the action in the list": [_listed()],
         "an error, and the action in the list as failed": [_listed(status="failed")],
         "an error, and no list": None,
         "noSend: an error, and the action in the list": [_listed(status="nosend")]}
# (the action, how the wallet ends): exit code, its words, the record, what a second run says
# (None: it asks the wallet).
ENDINGS = {
    "sent": (ACTION, {"txid": TXID}, 0, [], SENT, WAS_SENT),
    "refused": (ACTION, REFUSED, 1, REFUSAL, NOT_SENT, None),
    "refused, in a 200": (ACTION, {"error": "User denied the request"}, 1, REFUSAL, NOT_SENT, None),
    "refused, by isError in a 200": (ACTION, {"isError": True, "message": "User denied the request"},
                                     1, REFUSAL, NOT_SENT, None),
    "an error, and the action in the list": (ACTION, REFUSED, 1, SHOWN, OPEN, UNKNOWN),
    "an error in a 200, and the action in the list": (
        ACTION, {"error": "User denied the request"}, 1, SHOWN, OPEN, UNKNOWN),
    "an error, and the action in the list as failed": (
        ACTION, REFUSED, 1, [*UNKNOWN, AGAIN, "status failed"], OPEN, UNKNOWN),
    "an error, and no list": (ACTION, REFUSED, 1, [
        *UNKNOWN, AGAIN, "User denied the request", "could not read your wallet's list"], OPEN,
        UNKNOWN),
    "the review-actions answer": (ACTION, FakeResponse(400, REVIEW), 1, [
        *UNKNOWN, NAMED_TXID, "WERR_REVIEW_ACTIONS"], OPEN, [*UNKNOWN, NAMED_TXID]),
    "the review-actions code alone": (ACTION, FakeResponse(400, {"code": 5, "message": "review"}),
                                      1, [*UNKNOWN, "review"], OPEN, UNKNOWN),
    "an error that names a txid": (ACTION, FakeResponse(400, {"message": "no", "txid": SECOND}), 1,
                                   [*UNKNOWN, NAMED_TXID], OPEN, [*UNKNOWN, NAMED_TXID]),
    "isError in a 200, with a txid": (ACTION, REVIEW, 1, [*UNKNOWN, NAMED_TXID], OPEN,
                                      [*UNKNOWN, NAMED_TXID]),
    "the wallet's own timeout (408)": (ACTION, FakeResponse(408, {"message": "timed out"}), 1,
                                       [*UNKNOWN, "Your wallet answered", "timed out"], OPEN,
                                       UNKNOWN),
    "an error that is no object": (ACTION, FakeResponse(400, ["no"]), 1, [
        *UNKNOWN, "Your wallet answered", "HTTP 400"], OPEN, UNKNOWN),
    "the wallet is not reached": (ACTION, AWAY, 1, UNREACHED, NOT_SENT, None),
    "no answer in time": (ACTION, LATE, 1, UNKNOWN, OPEN, UNKNOWN),
    "the connection is lost": (ACTION, DROPPED, 1, UNKNOWN, OPEN, UNKNOWN),
    "the wallet failed": (ACTION, FakeResponse(500, {"message": "internal error"}), 1,
                          [*UNKNOWN, "Your wallet answered", "internal error"], OPEN, UNKNOWN),
    "an answer that is no JSON": (ACTION, FakeResponse(502), 1, UNKNOWN, OPEN, UNKNOWN),
    "an answer that is no object": (ACTION, ["ok"], 1, UNKNOWN, OPEN, UNKNOWN),
    "an answer that names no txid": (ACTION, {"txid": None}, 1,
                                     [*UNKNOWN, "the wallet named no txid"], OPEN, UNKNOWN),
    "interrupted": (ACTION, KeyboardInterrupt(), 1, UNKNOWN, OPEN, UNKNOWN),
    "the process is ended": (ACTION, SystemExit(9), 9, [], OPEN, UNKNOWN),
    "noSend: made": (NO_SEND, {"txid": TXID}, 0, [], MADE, WAS_MADE),
    "noSend: made, no txid": (NO_SEND, {"txid": None}, 0, [], MADE, [
        "MADE AND NOT SENT, as noSend asked: the wallet named no txid"]),
    "noSend: refused": (NO_SEND, REFUSED, 1, ["The transaction was NOT MADE"], NOT_SENT, None),
    "noSend: an error, and the action in the list": (NO_SEND, REFUSED, 1, UNMADE, OPEN, UNMADE),
    "noSend: not reached": (NO_SEND, AWAY, 1, ["The transaction was NOT MADE"], NOT_SENT, None),
    "noSend: no answer in time": (NO_SEND, LATE, 1, UNMADE, OPEN, UNMADE),
}


@pytest.mark.parametrize("ending", ENDINGS)
def test_every_ending_of_execute_action(asked, monkeypatch, capsys, ending):
    action, asked.how, code, words, record, second = ENDINGS[ending]
    asked.listed = LISTS.get(ending, [])
    ended, out, said = _execute(monkeypatch, capsys, action)
    assert ended == code and all(word in out.get("message", "") for word in words), said
    assert _state() == record and len(asked.waits) == 1
    assert [r["state"] for r in asked.disk[0]] == ["action-asked"]      # before the wallet
    if code == 1:
        assert str(payment.PENDING_DIR.parent / record[0]) in out["message"]
    if action is NO_SEND:
        assert "BE SENT" not in said and "NOT SENT:" not in said
    before = [file.read_bytes() for file in (*_files("pending"), *_files("closed"))]
    asked.how = {"txid": SECOND}
    again, out, said = _execute(monkeypatch, capsys, action)
    if second is None:
        assert again == 0 and out["txid"] == SECOND and len(asked.waits) == 2
        return
    assert again == 1 and len(asked.waits) == 1, said
    assert all(word in out["message"] for word in second), said
    assert "This run did not ask your wallet" in out["message"] and "--again" in out["message"]
    assert before == [file.read_bytes() for file in (*_files("pending"), *_files("closed"))]


@pytest.mark.parametrize("first", ["sent", "no answer in time", "noSend: made"])
def test_again_asks_the_wallet_anew_and_says_first_what_that_makes(
        asked, monkeypatch, capsys, first):
    action, asked.how, *_ = ENDINGS[first]
    _execute(monkeypatch, capsys, action)
    asked.how = {"txid": SECOND}
    code, out, said = _execute(monkeypatch, capsys, action, "--again")
    assert code == 0 and out["txid"] == SECOND and len(asked.waits) == 2
    assert "makes a second transaction if the first was " + (
        "made" if action is NO_SEND else "sent") in said
    # The record is the new one's, and a plain run stops on it.
    assert _state() == (MADE if action is NO_SEND else SENT) and _files("pending") == []
    code, out, _ = _execute(monkeypatch, capsys, action)
    assert code == 1 and SECOND in out["message"] and len(asked.waits) == 2


def test_the_record_keeps_every_txid_in_order(asked, monkeypatch, capsys):
    third = "56" * 32
    _execute(monkeypatch, capsys)
    asked.how = FakeResponse(400, REVIEW)
    assert _execute(monkeypatch, capsys, ACTION, "--again")[0] == 1
    asked.how = {"txid": third}
    assert _execute(monkeypatch, capsys, ACTION, "--again")[0] == 0
    record = json.loads(_files("closed")[0].read_text())
    assert (record["txid"], record["txids"]) == (third, [TXID, SECOND, third])
    code, out, _ = _execute(monkeypatch, capsys)
    assert code == 1 and len(asked.waits) == 3 and f"WAS SENT: txid {third}" in out["message"]
    assert f"answers have named txid {TXID} and {SECOND}." in out["message"]


def test_an_answer_that_names_two_transactions_is_not_said_to_be_of_one_action(
        asked, monkeypatch, capsys):
    asked.how = FakeResponse(400, dict(REVIEW, sendWithResults=[
        {"txid": OTHER_TXID, "status": "sending"}, {"txid": SECOND, "status": "sending"}]))
    for _ in range(2):
        code, out, _ = _execute(monkeypatch, capsys)
        assert code == 1 and len(asked.waits) == 1
        assert f"answers have named txid {SECOND} and {OTHER_TXID}." in out["message"]
        assert "for this action." not in out["message"]


# What the wallet lists after a plain refusal, and whether it is this action.
TWICE = dict(ACTION, outputs=ACTION["outputs"] * 2)
LISTED = {
    "the action": (ACTION, _listed(), True),
    "its script in capitals": (dict(ACTION, outputs=[{"satoshis": 1, "lockingScript": "ab"}]),
                               _listed(outputs=[{"satoshis": 1, "lockingScript": "AB"}]), True),
    "its script not told": (ACTION, _listed(outputs=[{"satoshis": 1}]), True),
    "its script stored without the space round it": (
        dict(ACTION, outputs=[{"satoshis": 1, "lockingScript": " 51\n"}]), _listed(), True),
    "its script listed with a space": (
        ACTION, _listed(outputs=[{"satoshis": 1, "lockingScript": "51 "}]), True),
    "its outputs an empty list": (ACTION, _listed(outputs=[]), True),
    "its outputs not told": (ACTION, _listed(outputs=None), True),
    "another description": (ACTION, _listed(description="another"), False),
    "another script": (ACTION, _listed(outputs=[{"satoshis": 1, "lockingScript": "52"}]), False),
    "other satoshis": (ACTION, _listed(outputs=[{"satoshis": 2, "lockingScript": "51"}]), False),
    "one output of its two": (TWICE, _listed(), False),
}


@pytest.mark.parametrize("listed", LISTED)
def test_an_action_is_known_in_the_wallet_s_list_by_its_description_and_outputs(
        asked, monkeypatch, capsys, listed):
    action, entry, same = LISTED[listed]
    asked.how, asked.listed = REFUSED, [entry]
    _execute(monkeypatch, capsys, action)
    assert _state() == (OPEN if same else NOT_SENT)


def _among(entry, newer, first="oldest"):
    """The wallet's list: ``entry`` under ``newer`` actions, and as many older ones."""
    others = [{"txid": f"{i:064x}", "status": "completed", "description": "other", "outputs": []}
              for i in range(1, 2 * newer + 101)]
    listed = [*others[newer:], entry, *others[:newer]]
    return listed if first == "oldest" else listed[::-1]


@pytest.mark.parametrize("first", ["oldest", "newest"])
@pytest.mark.parametrize("newer", [0, 49, 50, 51, 1000])
def test_an_action_under_newer_ones_is_found_in_the_list(asked, monkeypatch, capsys, newer, first):
    asked.how, asked.listed = REFUSED, _among(_listed(), newer, first)
    code, out, _ = _execute(monkeypatch, capsys)
    assert code == 1 and all(word in out["message"] for word in SHOWN) and _state() == OPEN
    assert _execute(monkeypatch, capsys)[0] == 1 and len(asked.waits) == 1


def test_a_script_with_a_space_round_it_is_the_same_action(asked, monkeypatch, capsys):
    assert _execute(monkeypatch, capsys)[0] == 0
    assert _execute(monkeypatch, capsys, dict(ACTION, outputs=[
        {"satoshis": 1, "lockingScript": "51\n"}]))[0] == 1 and len(asked.waits) == 1


def _slow(asked, monkeypatch):
    """Every look at the wallet's list takes a second and a half of the clock that bounds it."""
    monkeypatch.setattr(metanet.time, "monotonic", lambda: asked.looks * 1.5)


def test_a_list_not_read_to_its_end_in_time_is_not_known(asked, monkeypatch, capsys):
    asked.how, asked.listed = REFUSED, _among(_listed(description="another"), 1000)
    _slow(asked, monkeypatch)
    code, out, _ = _execute(monkeypatch, capsys)
    assert code == 1 and "could not read your wallet's list" in out["message"]
    assert _state() == OPEN and asked.looks == 20
    assert _execute(monkeypatch, capsys)[0] == 1 and len(asked.waits) == 1


# --- a payment the wallet refused: the same list, read as deep --------------------------------

PAID_FOR = "User denied the request"
REFUSALS = {"a plain error": REFUSED, "an error in a 200": {"error": PAID_FOR},
            "isError in a 200": {"isError": True, "message": PAID_FOR}}
BUYS = pytest.mark.parametrize("buys", ["pay", "upload"])


def _buy(buys, storage):  # noqa: F811
    return PAY if buys == "pay" else storage.argv


@pytest.fixture
def paying(asked, door, storage):  # noqa: F811
    """The wallet of ``asked``, for a payment; the door quotes as often as it is asked."""
    door.quotes = 9
    return asked


@BUYS
@pytest.mark.parametrize("refusal", REFUSALS)
def test_a_refused_payment_whose_list_cannot_be_read_is_not_asked_for_again(
        paying, door, storage, monkeypatch, capsys, refusal, buys):  # noqa: F811
    paying.how, paying.listed = REFUSALS[refusal], None
    if buys == "pay":
        monkeypatch.setattr("test_payment_status.URL", URL)
    argv = _buy(buys, storage)
    code, _, said = _run(monkeypatch, capsys, "helpers", *argv)
    [record] = payment.PENDING_DIR.glob("*.json")
    assert code == 1 and PAID_FOR in said and "retry-payment" in said
    for later in (0, 400, 2000):                # the quote open, just over, long over
        door.now[0] += later
        code, _, said = _run(monkeypatch, capsys, "helpers", *argv)
        assert code == 1 and len(paying.waits) == 1, said
        assert "could not be asked" in said and "Do not pay again until" in said
        assert "--pay-again" in said and str(record) in said
    assert _run(monkeypatch, capsys, "helpers", "retry-payment", str(record))[0] == 1
    assert len(paying.waits) == 1 and record.is_file()
    # Its list read whole and empty, the wallet is asked for a new one.
    paying.listed = []
    _run(monkeypatch, capsys, "helpers", *argv)
    assert len(paying.waits) == 2


def test_only_the_user_s_word_pays_while_the_list_cannot_be_read(
        paying, door, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr("test_payment_status.URL", URL)
    paying.how, paying.listed = REFUSED, None
    _run(monkeypatch, capsys, "helpers", *PAY)
    _run(monkeypatch, capsys, "helpers", *PAY, "--pay-again")
    assert len(paying.waits) == 2


def test_a_wallet_never_reached_is_asked_again(paying, door, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr("test_payment_status.URL", URL)
    paying.how, paying.listed = AWAY, None
    monkeypatch.setattr(payment, "FIND_INTERVAL", 1000)
    for asks in (1, 2):
        assert _run(monkeypatch, capsys, "helpers", *PAY)[0] == 1 and len(paying.waits) == asks


@BUYS
@pytest.mark.parametrize("first", ["oldest", "newest"])
@pytest.mark.parametrize("newer", [0, 50, 51, 1000])
def test_a_refused_payment_under_newer_actions_is_found(
        paying, door, storage, monkeypatch, capsys, newer, first, buys):  # noqa: F811
    if buys == "pay":
        monkeypatch.setattr("test_payment_status.URL", URL)
    paying.how = REFUSED
    paying.listed = lambda script: _among({"txid": SECOND, "status": "unsigned", "outputs": [
        {"satoshis": 5, "lockingScript": script}]}, newer, first)
    argv = _buy(buys, storage)
    assert _run(monkeypatch, capsys, "helpers", *argv)[0] == 1
    [record] = payment.PENDING_DIR.glob("*.json")
    assert json.loads(record.read_text())["wallet_status"] == "unsigned"
    # A later look, by hand or by the same request, still finds it: it is never "gone".
    door.now[0] += 2000
    assert _run(monkeypatch, capsys, "helpers", "retry-payment", str(record))[0] == 1
    assert json.loads(record.read_text())["wallet_status"] == "unsigned"
    assert _run(monkeypatch, capsys, "helpers", *argv)[0] == 1 and len(paying.waits) == 1


def test_a_refused_payment_whose_list_is_not_read_in_time_is_not_known(
        paying, door, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr("test_payment_status.URL", URL)
    paying.how, paying.listed = REFUSED, _among(_listed(), 1000)
    with monkeypatch.context() as slow:
        _slow(paying, slow)
        for _ in range(2):
            paying.looks = 0
            assert _run(monkeypatch, capsys, "helpers", *PAY)[0] == 1 and len(paying.waits) == 1
    assert [f.name for f in payment.PENDING_DIR.glob("*.json")]


@pytest.mark.parametrize("error", [FakeResponse(400, REVIEW), {"error": "no", "txid": SECOND},
                                   FakeResponse(408, {"message": "timed out"})],
                         ids=["the review-actions answer", "a txid", "the wallet's timeout"])
def test_an_error_that_may_stand_beside_a_payment_is_no_refusal(
        paying, door, monkeypatch, capsys, error):  # noqa: F811
    monkeypatch.setattr("test_payment_status.URL", URL)
    paying.how = error                          # and the list shows nothing
    code, _, said = _run(monkeypatch, capsys, "helpers", *PAY)
    assert code == 1 and "refused" not in said and "Your wallet answered (" in said
    assert _run(monkeypatch, capsys, "helpers", *PAY)[0] == 1 and len(paying.waits) == 1
    assert len(list(payment.PENDING_DIR.glob("*.json"))) == 1


# --- a read of the list that missed anything is not "nothing" ----------------------------------

ROWS = [{"txid": f"{i:064x}", "status": "completed", "description": "other", "outputs": []}
        for i in range(1, 301)]


NEW = ROWS[200:202]
FROM_START = 5                                  # the look that reads the list's first page


def _at(look, act):
    """``act`` on the rows (and the limit), at that one look."""
    return lambda now, rows, limit: act(rows, limit) if now == look else None


def _place(at, look, act):
    """The transaction among 99 others at ``at`` (None: not yet); ``act`` at that one look."""
    def build(ours):
        rows = ROWS[:99] if at is not None else ROWS[:100]
        if at is not None:
            rows.insert(at, ours)
        return rows, _at(look, lambda rows, limit: act(rows, limit, ours))
    return build


def _leaves(ours):
    return [*ROWS[:50], ours, *ROWS[50:]], _at(FROM_START + 1, lambda rows, limit: (
        rows.__delitem__(slice(0, 2))))


def _short(ours):
    return [*ROWS[:75], ours, *ROWS[75:99]], lambda look, rows, limit: (
        {"actions": ROWS[:min(limit, 20)]})


def _one_page(answer):
    """40 actions, so one page holds them all and no two pages share an entry; every look at
    them is answered with ``answer`` of the rows."""
    def build(ours):
        return [*ROWS[:30], ours, *ROWS[30:39]], lambda look, rows, limit: (
            {"actions": answer(rows)[:limit]})
    return build


def _true(ours):
    return [*ROWS[:75], ours, *ROWS[75:99]], lambda look, rows, limit: {"totalActions": True}


def _changing(ours):
    return ROWS[:100], lambda look, rows, limit: rows.append(ROWS[look % 300])


def _swap(rows, removed, at, *added):
    """As many actions leave the list, from ``removed`` on, as are ``added`` at ``at``."""
    del rows[removed:removed + len(added)]
    rows[at:at] = added


def _late_one(ours):
    return ROWS[:100], _at(3, lambda rows, limit: _swap(rows, 10, 99, ours))


def _from_the_start(ours):
    """301 actions, so 100 are read from each end; then those from the start, upward."""
    return [*ROWS[:50], ours, *ROWS[50:]], _at(FROM_START + 1, lambda rows, limit: _swap(
        rows, 5, 299, *NEW))


def _never_the_same(ours):
    return ROWS[:100], lambda look, rows, limit: _swap(rows, 99, 0, ROWS[100 + look % 200])


def _bare(rows):
    """Actions that carry neither a txid nor a reference."""
    return [{"status": "completed", "description": row["txid"], "outputs": []} for row in rows]


def _nameless(ours):
    rows = _bare(ROWS[:99])
    rows.insert(49, ours)
    return rows, _at(3, lambda rows, limit: _swap(rows, 98, 0, *_bare(NEW)))


def _unsigned(txid):
    """Actions not signed yet all carry one ``txid`` that names nothing; each has a reference
    of its own.  One stands on either side of ours, two places apart."""
    def build(ours):
        rows = [{"txid": txid, "reference": row["txid"], "status": "unsigned",
                 "description": "other", "outputs": []} for row in ROWS[:101]]
        rows, new = [*rows[:49], ours, *rows[49:99]], rows[99:]
        return rows, _at(3, lambda rows, limit: _swap(rows, 98, 0, *new))
    return build


# How the list is and what happens as it is read, and whether the read then finds the
# transaction (else it is not known).  Look 1 is the count, look 2 the page from 50 on,
# look 3 the one before it; with 301 actions three pages from the end, then three from
# the start; with 40 actions look 2 is the only page.
MISSED = {
    "newest first, one more between two pages": (
        _place(49, 3, lambda rows, limit, ours: rows.insert(0, ROWS[200])), True),
    "oldest first, one more right after the count": (
        _place(None, 2, lambda rows, limit, ours: rows.append(ours)), True),
    "an entry leaves between two pages": (_leaves, True),
    "every page shorter than asked": (_short, False),
    "the only page, 20 of its 40 actions": (_one_page(lambda rows: rows[:20]), False),
    "the only page, one of its 40 entries no object": (
        _one_page(lambda rows: [*rows[:30], "x", *rows[31:]]), False),
    "an empty page in the middle": (
        _place(75, 2, lambda rows, limit, ours: {"actions": []}), True),
    "a page of entries that are no objects": (
        _place(75, 2, lambda rows, limit, ours: {"actions": ["x"] * limit}), True),
    "a total that is true": (_true, False),
    "a page with another total": (
        _place(75, 2, lambda rows, limit, ours: {"totalActions": 101, "actions": ROWS[:limit]}),
        True),
    "a page that fails after the count": (
        _place(25, 3, lambda rows, limit, ours: FakeResponse(400, {"message": "not now"})), False),
    "a list that never stops changing": (_changing, False),
    "newest first, one more and one fewer": (
        _place(49, 3, lambda rows, limit, ours: _swap(rows, 99, 0, NEW[0])), True),
    "newest first, two more and two fewer": (
        _place(49, 3, lambda rows, limit, ours: _swap(rows, 98, 0, *NEW)), True),
    "oldest first, one more and one fewer": (_late_one, True),
    "oldest first, two more and two fewer, read from the start": (_from_the_start, True),
    "one more and one fewer at every look": (_never_the_same, False),
    "two more and two fewer, no action with a txid or a reference": (_nameless, True),
    "two more and two fewer, unsigned actions known by reference": (_unsigned("0" * 64), True),
    "the same, their txid an empty text": (_unsigned(""), True),
}


@pytest.mark.parametrize("asks", ["execute-action", "pay"])
@pytest.mark.parametrize("missed", MISSED)
def test_a_read_that_missed_anything_is_not_nothing(
        paying, door, monkeypatch, capsys, missed, asks):  # noqa: F811
    monkeypatch.setattr("test_payment_status.URL", URL)
    monkeypatch.setattr(metanet, "SCAN_CAP", 100)
    # The clock that bounds the read: each look takes a tenth of a second, a pause its length.
    monkeypatch.setattr(metanet.time, "monotonic", lambda: door.now[0] + paying.looks / 10)
    build, found = MISSED[missed]
    rows = []

    def listed(script):
        if not rows:
            made, paying.turn = build(_listed() if asks != "pay" else {
                "txid": SECOND, "status": "unsigned",
                "outputs": [{"satoshis": 5, "lockingScript": script}]})
            rows.extend(made)
        return rows
    paying.how, paying.listed = REFUSED, listed
    argv = PAY if asks == "pay" else ["execute-action", json.dumps(ACTION)]
    began = door.now[0]
    code, _, said = _run(monkeypatch, capsys, "helpers", *argv)
    looks, took = paying.looks, door.now[0] - began + paying.looks / 10
    assert code == 1 and _run(monkeypatch, capsys, "helpers", *argv)[0] == 1
    assert len(paying.waits) == 1               # two runs, asked once
    [record] = payment.PENDING_DIR.glob("*.json")
    if asks != "pay":
        assert ("lists an action with this description" if found else
                "could not read your wallet's list") in said
    else:
        assert ("not yet sent" if found else "could not be asked") in said
    assert looks < 200 and took < 32            # the reads are bounded, and so is their time


def test_a_list_that_settles_is_read_again_and_shows_nothing(asked, door, monkeypatch, capsys):  # noqa: F811
    asked.how, asked.listed = REFUSED, ROWS[:100]
    asked.turn = _at(3, lambda rows, limit: rows.append(ROWS[200]))
    code, out, _ = _execute(monkeypatch, capsys)
    assert code == 1 and "NOT SENT" in out["message"] and _state() == NOT_SENT
    assert asked.looks == 3 + 4                 # cut short at its third look, then read whole


@pytest.mark.parametrize("known", ["txid", "reference"])
def test_an_action_is_the_same_one_on_two_pages_by_what_names_it(
        asked, monkeypatch, capsys, known):
    asked.how = REFUSED
    asked.listed = [{known: row["txid"], "status": "sending", "description": "other",
                     "outputs": []} for row in ROWS[:100]]

    def turn(look, rows, limit):
        for row in rows:
            row["status"] = f"at look {look}"
    asked.turn = turn
    code, out, _ = _execute(monkeypatch, capsys)
    assert code == 1 and "NOT SENT" in out["message"] and _state() == NOT_SENT
    assert asked.looks == 4                     # the count and three pages, read once


def test_the_pages_of_a_read_overlap_by_one_action_and_reach_as_deep(monkeypatch):
    for total, pages in ((0, 0), (1, 1), (50, 1), (51, 2), (100, 3), (5000, 103), (5001, 104),
                         (10_000, 206), (12_000, 206)):
        asks, rows = [], [{"txid": f"{i:064x}"} for i in range(total)]

        def listing(method, params, timeout=30):
            asks.append(params)
            at = params.get("offset", 0)
            return {"totalActions": total, "actions": rows[at:at + params["limit"]]}
        monkeypatch.setattr(metanet, "_call", listing)
        assert metanet.scan_actions(lambda action: False, metanet.SCAN_CAP)[0] == []
        spans = sorted((ask["offset"], ask["offset"] + ask["limit"]) for ask in asks[1:])
        assert len(spans) == pages and all(stop - start <= 50 for start, stop in spans)
        read = {at for span in spans for at in range(*span)}
        assert read == {*range(min(total, 5000)), *range(max(0, total - 5000), total)}
        apart = [after[0] - before[1] for before, after in zip(spans, spans[1:])]
        assert [gap for gap in apart if gap != -1] == ([2000] if total == 12_000 else [])


# --- an answer that may stand beside a payment, and a wallet's own failure ----------------------

STANDS = {"the review-actions answer": (FakeResponse(400, REVIEW), [SECOND]),
          "the review-actions code alone": (FakeResponse(400, {"code": 5, "message": "no"}), []),
          "a txid": ({"error": "no", "txid": SECOND}, [SECOND]),
          "a txid in a 5xx": (FakeResponse(500, {"message": "no", "txid": SECOND}), [SECOND]),
          "two txids": (FakeResponse(400, dict(REVIEW, txid=OTHER_TXID)), [OTHER_TXID, SECOND]),
          **{f"a success with a txid and {what}": (dict({"txid": SECOND}, **tx), [SECOND])
             for what, tx in {
                 "no transaction": {}, "a null one": {"tx": None}, "an empty one": {"tx": []},
                 "text for one": {"tx": "beef"}, "no bytes for one": {"tx": [1, 256]},
                 "an object that is no bytes": {"tx": {"a": 1}}}.items()},
          "a success that names one only as sent": (
              {"sendWithResults": [{"txid": SECOND, "status": "sending"}]}, [SECOND]),
          "a success with a transaction's bytes and no txid": ({"tx": [1, 2, 3]}, []),
          "the wallet's timeout": (FakeResponse(408, {"message": "timed out"}), []),
          "the wallet's timeout, no JSON": (FakeResponse(408), []),
          "the wallet's timeout, naming one": (
              FakeResponse(408, {"message": "timed out", "txid": SECOND}), [SECOND])}


@BUYS
@pytest.mark.parametrize("error", STANDS)
def test_after_an_answer_that_may_stand_beside_a_payment_only_the_user_s_word_pays(
        paying, door, storage, monkeypatch, capsys, error, buys):  # noqa: F811
    if buys == "pay":
        monkeypatch.setattr("test_payment_status.URL", URL)
    argv = _buy(buys, storage)
    paying.how, txids = STANDS[error]           # and the list shows nothing
    code, _, said = _run(monkeypatch, capsys, "helpers", *argv)
    assert code == 1 and all(txid in said for txid in txids)
    [path] = payment.PENDING_DIR.glob("*.json")
    assert json.loads(path.read_text()).get("txids", []) == txids
    for later in (400, 2000, 90_000):           # the quote just over, long over, a day over
        door.now[0] += later
        for command in (argv, ["retry-payment", str(path)]):
            code, _, said = _run(monkeypatch, capsys, "helpers", *command)
            assert code == 1 and len(paying.waits) == 1, said
            assert all(txid in said for txid in txids) and "will make a new payment" not in said
            assert "Do not pay again" in said and "look in your wallet" in said
            assert "`retry-payment` on this record looks again" in said and "--pay-again" in said
    assert path.is_file()
    _run(monkeypatch, capsys, "helpers", *argv, "--pay-again")
    assert len(paying.waits) == 2


@BUYS
@pytest.mark.parametrize("answer", [{}, {"tx": []}, {"signableTransaction": {}}])
def test_a_success_that_names_no_transaction_is_a_lost_answer(
        paying, door, storage, monkeypatch, capsys, answer, buys):  # noqa: F811
    if buys == "pay":
        monkeypatch.setattr("test_payment_status.URL", URL)
    paying.how = answer
    _run(monkeypatch, capsys, "helpers", *_buy(buys, storage))
    [path] = payment.PENDING_DIR.glob("*.json")
    record = json.loads(path.read_text())
    assert record["wallet_call"] == "no-answer" and "txids" not in record


def test_a_payment_named_then_listed_unsent_then_gone_still_waits_for_the_user(
        paying, door, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr("test_payment_status.URL", URL)
    paying.how = STANDS["a txid"][0]
    paying.listed = lambda script: [{"txid": SECOND, "status": "unsigned", "outputs": [
        {"satoshis": 5, "lockingScript": script}]}]
    _run(monkeypatch, capsys, "helpers", *PAY)
    [path] = payment.PENDING_DIR.glob("*.json")
    door.now[0] += 400
    code, _, said = _run(monkeypatch, capsys, "helpers", *PAY)
    assert code == 1 and "`pay` makes a new payment" not in said and "--pay-again" in said
    paying.listed = []
    for command in (["retry-payment", str(path)], PAY):
        code, _, said = _run(monkeypatch, capsys, "helpers", *command)
        assert code == 1 and SECOND in said and path.is_file()
    assert len(paying.waits) == 1


@BUYS
@pytest.mark.parametrize("error", [FakeResponse(500, {"message": "internal error"}),
                                   FakeResponse(503, {"error": "storage"}),
                                   FakeResponse(400, ["no"])],
                         ids=["500", "503", "no object"])
def test_a_wallet_s_own_failure_is_no_refusal_of_a_payment(
        paying, door, storage, monkeypatch, capsys, error, buys):  # noqa: F811
    if buys == "pay":
        monkeypatch.setattr("test_payment_status.URL", URL)
    argv = _buy(buys, storage)
    paying.how = error                          # and the list shows nothing
    code, _, said = _run(monkeypatch, capsys, "helpers", *argv)
    [path] = payment.PENDING_DIR.glob("*.json")
    assert code == 1 and "refused" not in said and "Your wallet answered (" in said
    for command in (argv, ["retry-payment", str(path)]):
        assert _run(monkeypatch, capsys, "helpers", *command)[0] == 1
        assert len(paying.waits) == 1 and path.is_file()
    # As after a lost answer: a payment that appears is found.
    paying.listed = lambda script: [{"txid": SECOND, "status": "unsigned", "outputs": [
        {"satoshis": 5, "lockingScript": script}]}]
    door.now[0] += 2000
    code, _, said = _run(monkeypatch, capsys, "helpers", *argv)
    assert code == 1 and "not yet sent" in said and len(paying.waits) == 1


def test_a_transaction_known_as_another_action_s_is_not_this_one(asked, monkeypatch, capsys):
    asked.how = {"txid": SECOND}
    assert _execute(monkeypatch, capsys, TWICE)[0] == 0
    asked.how, asked.listed = REFUSED, [_listed(TWICE)]     # it holds all of ACTION's outputs
    code, out, _ = _execute(monkeypatch, capsys)
    assert code == 1 and "The transaction was NOT SENT" in out["message"]


@pytest.mark.parametrize("first,record,words", [
    ("sent", SENT, WAS_SENT), ("no answer in time", OPEN, UNKNOWN)])
def test_a_second_request_refused_leaves_what_the_first_one_s_record_knows(
        asked, monkeypatch, capsys, first, record, words):
    _, asked.how, *_ = ENDINGS[first]
    _execute(monkeypatch, capsys)
    before = [file.read_bytes() for file in (*_files("pending"), *_files("closed"))]
    asked.how = REFUSED
    code, out, _ = _execute(monkeypatch, capsys, ACTION, "--again")
    assert code == 1 and all(word in out["message"] for word in [*REFUSAL, *words])
    assert _state() == record
    assert before == [file.read_bytes() for file in (*_files("pending"), *_files("closed"))]
    code, out, _ = _execute(monkeypatch, capsys)
    assert code == 1 and len(asked.waits) == 2 and all(word in out["message"] for word in words)


def test_a_second_request_not_known_still_names_the_transaction_that_was_sent(
        asked, monkeypatch, capsys):
    _execute(monkeypatch, capsys)
    asked.how = LATE
    code, out, _ = _execute(monkeypatch, capsys, ACTION, "--again")
    assert code == 1 and TXID in out["message"]
    code, out, _ = _execute(monkeypatch, capsys)
    assert code == 1 and len(asked.waits) == 2
    assert all(word in out["message"] for word in (*UNKNOWN, *WAS_SENT))


def test_again_with_no_earlier_request_says_nothing_of_one(asked, monkeypatch, capsys):
    code, out, said = _execute(monkeypatch, capsys, ACTION, "--again")
    assert code == 0 and "second transaction" not in said


def test_a_template_with_no_outputs_that_the_wallet_refuses_ends_in_words(
        asked, monkeypatch, capsys):
    asked.how = REFUSED
    for outputs in (None, [], ["51"]):
        code, out, _ = _execute(monkeypatch, capsys, dict(ACTION, outputs=outputs), "--again")
        assert code == 1 and "The transaction was NOT SENT" in out["message"]


def _with(**changed):
    return dict(ACTION, **changed)


TWO_OUTPUTS = [{"satoshis": 1, "lockingScript": "51"}, {"satoshis": 2, "lockingScript": "ab"}]
PAIRS = {
    "another key order": (True, ACTION, {
        "outputs": [{"lockingScript": "51", "satoshis": 1}], "description": "inscribe"}),
    "what the wallet is not asked": (True, ACTION, _with(costs={"total": 3})),
    "1 and 1.0": (True, ACTION, _with(outputs=[{"satoshis": 1.0, "lockingScript": "51"}])),
    "no options and none set": (True, ACTION, _with(options={})),
    "no options and null": (True, ACTION, _with(options=None)),
    "noSend absent and false": (True, ACTION, _with(options={"noSend": False})),
    "every option absent and at its default": (True, ACTION, _with(options={
        "signAndProcess": True, "acceptDelayedBroadcast": True, "randomizeOutputs": True,
        "returnTXIDOnly": False, "noSend": False, "knownTxids": [], "noSendChange": [],
        "sendWith": [], "trustSelf": None})),
    "labels absent and the helper's own": (True, ACTION, _with(labels=["app:x402"])),
    "labels absent and null": (True, ACTION, _with(labels=None)),
    "labels in another order": (True, _with(labels=["a", "b"]), _with(labels=["b", "a"])),
    "a script in capitals": (True, _with(outputs=TWO_OUTPUTS), _with(outputs=[
        TWO_OUTPUTS[0], dict(TWO_OUTPUTS[1], lockingScript="AB")])),
    "outputs in another order": (False, _with(outputs=TWO_OUTPUTS),
                                 _with(outputs=TWO_OUTPUTS[::-1])),
    "a description": (False, ACTION, _with(description="another")),
    "an output": (False, ACTION, _with(outputs=[{"satoshis": 2, "lockingScript": "51"}])),
    "other labels": (False, ACTION, _with(labels=["a"])),
    "noSend": (False, ACTION, NO_SEND),
    "acceptDelayedBroadcast": (False, ACTION, _with(options={"acceptDelayedBroadcast": False})),
}


@pytest.mark.parametrize("pair", PAIRS)
def test_the_same_action_is_what_the_wallet_is_asked(asked, monkeypatch, capsys, pair):
    same, first, second = PAIRS[pair]
    assert _execute(monkeypatch, capsys, first)[0] == 0
    assert _execute(monkeypatch, capsys, second)[0] == (1 if same else 0)
    assert len(asked.waits) == (1 if same else 2)


def test_nothing_is_asked_when_the_record_cannot_be_written(asked, monkeypatch, capsys):
    def full(*_):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(payment, "_save_pending", full)
    code, out, _ = _execute(monkeypatch, capsys)
    assert code == 1 and asked.waits == [] and "did not ask your wallet" in out["message"]


@pytest.mark.parametrize("closes", ["the closed folder", "nothing more"])
def test_an_action_whose_record_cannot_be_closed_is_not_asked_again(
        asked, monkeypatch, capsys, closes):
    save = payment._save_pending

    def broken(record, path=None):
        if record["state"] != "action-asked" and (
                closes == "nothing more" or path.parent != payment.PENDING_DIR):
            raise OSError(28, "No space left on device")
        return save(record, path)
    with monkeypatch.context() as full:
        full.setattr(payment, "_save_pending", broken)
        code, out, _ = _execute(monkeypatch, capsys)
    assert code == 0 and out["txid"] == TXID
    code, out, _ = _execute(monkeypatch, capsys)
    assert code == 1 and len(asked.waits) == 1
    assert (TXID in out["message"]) == (closes == "the closed folder")


def test_a_record_that_cannot_be_read_stops_as_not_known(asked, monkeypatch, capsys):
    asked.how = LATE
    _execute(monkeypatch, capsys)
    _files("pending")[0].write_text("{")
    code, out, _ = _execute(monkeypatch, capsys)
    assert code == 1 and len(asked.waits) == 1 and "MAY STILL BE SENT" in out["message"]


def test_a_run_beside_another_of_the_same_action_does_not_ask(asked, monkeypatch, capsys):
    asked.how = LATE
    _execute(monkeypatch, capsys)
    with payment._RecordLock(_files("pending")[0].stem) as held:
        assert held
        for flags in ([], ["--again"]):
            code, out, _ = _execute(monkeypatch, capsys, ACTION, *flags)
            assert code == 1 and "Let that run finish" in out["message"]
    assert len(asked.waits) == 1


def test_a_sent_action_whose_result_nobody_read_is_named_by_the_next_run(tmp_path):
    argv = ["helpers", "execute-action", json.dumps(ACTION)]
    code, said, actions = _real_run(tmp_path, *argv)
    assert code == 1 and actions == 1 and WAS_SENT[0] in said
    code, _, actions = _real_run(tmp_path, *argv, gone=())
    message = json.loads((tmp_path / "stdout").read_text())["message"]
    assert code == 1 and actions == 0 and WAS_SENT[0] in message


@ENTRIES
def test_an_action_s_record_stands_in_no_payment_s_way(asked, door, monkeypatch, capsys,  # noqa: F811
                                                       entry):
    asked.how = LATE
    _execute(monkeypatch, capsys)
    record = _files("pending")[0]
    code, _, said = _run(monkeypatch, capsys, entry, "retry-payment", str(record))
    assert code == 1 and "MAY STILL BE SENT" in said and "payment" not in said.lower().replace(
        "payment error", "").replace("paymenterror", "")
    asked.how = {"txid": TXID, "tx": [1, 2, 3]}
    door.paid.append(answer(200, KEPT))
    code, _, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 0 and str(record) not in said and record.is_file()


def test_the_wait_is_said_when_the_wallet_is_silent(asked, monkeypatch, capsys):
    monkeypatch.setattr(payment, "APPROVAL_NOTICE_AFTER", 0)
    import time
    post = requests.post

    def slow(url, **kwargs):
        time.monotonic()
        import threading
        threading.Event().wait(0.2)
        return post(url, **kwargs)
    monkeypatch.setattr(requests, "post", slow)
    _, _, said = _execute(monkeypatch, capsys)
    assert "Waiting for your wallet" in said and str(payment.PENDING_DIR) in said


# --- a paid answer can be asked for again -----------------------------------------------------

@pytest.fixture
def given(door, monkeypatch, capsys):  # noqa: F811
    """A request served and its answer written: its record is closed and delivered."""
    door.paid.append(answer(200, KEPT))
    code, out, _ = _run(monkeypatch, capsys, "helpers", *PAY)
    assert code == 0 and _record()[0] == "closed"
    door.first = out
    return door


def _disk():
    return {str(f): f.read_bytes() for folder in ("pending", "closed")
            for f in (payment.PENDING_DIR.parent / folder).glob("*") if f.is_file()}


NAMED = pytest.mark.parametrize("named", ["the closed path", "the path pay printed"])


def _ask_again(given, monkeypatch, capsys, entry="helpers", named="the closed path"):
    """retry-payment on the closed record: what it gave, nothing paid, presented or written."""
    path = _closed_path()
    if named != "the closed path":
        path = payment.PENDING_DIR / (json.loads(path.read_text())["request_id"] + ".json")
    disk, actions, presented = _disk(), len(given.actions), len(given.payments_presented())
    ended = _run(monkeypatch, capsys, entry, "retry-payment", str(path))
    assert _disk() == disk and len(given.actions) == actions
    assert len(given.payments_presented()) == presented
    return ended


@ENTRIES
@NAMED
def test_a_given_answer_is_given_again_from_the_door_s_kept_copy(
        given, monkeypatch, capsys, entry, named):
    given.status.append(answer(200, SERVED))
    code, out, said = _ask_again(given, monkeypatch, capsys, entry, named)
    assert code == 0 and out["payment"]["recovered"] == "door_kept_copy"
    assert "did not arrive" not in said and "door's kept copy" in said
    if entry == "helpers":
        first = given.first
        assert set(out) == set(first) and json.loads(out["body"]) == json.loads(first["body"])
        assert (out["status"], out["verdict"]) == (first["status"], first["verdict"])
        when = {key: out["payment"][key] for key in ("paid_at", "paid_ago")}
        said = "This is the answer to the payment made at {paid_at}, {paid_ago} ago. "
        assert out["payment"] == {
            **first["payment"], "recovered": "door_kept_copy", **when,
            "message": said.format(**when) + first["payment"]["message"]}
    else:
        assert out["result"] == KEPT["result"]
    # What `pay` does for the request is as before: a new purchase.
    given.quotes, given.txids = 1, [SECOND]
    given.paid.append(answer(200, {"ok": True}))
    assert _run(monkeypatch, capsys, entry, *PAY)[0] == 0 and len(given.actions) == 2


@ENTRIES
@pytest.mark.parametrize("said", [JOB, {"txid": TXID, "state": "served", "answer_kept": False,
                                        "poll_url": "/status/job1"}], ids=["job", "served"])
def test_a_job_s_link_is_given_and_not_read(given, monkeypatch, capsys, entry, said):
    given.status.append(answer(200, said))
    code, out, printed = _ask_again(given, monkeypatch, capsys, entry)
    body = json.loads(out["body"]) if entry == "helpers" else out
    assert code == 0 and body["poll_url"] == POLL and f"auth GET {POLL}" in printed
    assert given.asked(POLL) == [] and "kept copy" not in printed


SETTLED = ("is closed (delivered)", "he request was served, and it is settled", "a new purchase",
           "your decision")
NO_COPY = {
    "no copy kept": (answer(200, {"txid": TXID, "state": "served", "answer_kept": False,
                                  "detail": "larger than 2 MiB"}), "keeps no copy of the answer"),
    "no longer known": (answer(404, NOT_KNOWN), "a kept answer is kept for a time"),
    "the route is absent": (answer(404, {"error": "not found"}), "offers no route"),
}


@ENTRIES
@pytest.mark.parametrize("how", [*NO_COPY, "no route in the manifest"])
def test_with_no_copy_to_give_one_line_says_so(given, monkeypatch, capsys, entry, how):
    if how in NO_COPY:
        given.status.append(NO_COPY[how][0])
    else:
        given.manifest = {"capabilities": {}}
    code, out, said = _ask_again(given, monkeypatch, capsys, entry)
    line = out["message"] if entry == "helpers" else said.strip().splitlines()[-1]
    assert code == 1 and "\n" not in line and all(word in line for word in SETTLED)
    assert NO_COPY.get(how, (None, "offers no route"))[1] in line
    assert "operator" not in line and "do not pay" not in line.lower()


@pytest.mark.parametrize("said", [
    answer(200, SERVED, signed=False), answer(200, SERVED, headers={"identity": "02" + "ab" * 32}),
    answer(503, {"txid": TXID, "state": "unavailable"}), answer(200, dict(SERVED, txid=SECOND)),
    answer(200, dict(SERVED, answer={"status": 500, "body": {}})),
    answer(200, dict(JOB, poll_url="https://elsewhere.example/x")),
    requests.ConnectionError("away")],
    ids=["unsigned", "another key", "unavailable", "another payment", "no answer in it",
         "a link elsewhere", "no answer"])
def test_a_door_that_gives_no_final_word_now_can_be_asked_later(
        given, monkeypatch, capsys, said):
    given.status.append(said)
    code, out, _ = _ask_again(given, monkeypatch, capsys)
    assert code == 1 and len(given.asked()) == 1
    assert "gave no answer this helper can use" in out["message"]
    assert str(payment._recovery_command(_closed_path(), "retry-payment")) in out["message"]
    assert all(word in out["message"] for word in SETTLED)


def test_a_door_whose_manifest_cannot_be_read_can_be_asked_later(given, monkeypatch, capsys):
    given.manifest = None
    code, out, _ = _ask_again(given, monkeypatch, capsys)
    assert code == 1 and "manifest could not be read" in out["message"]
    assert str(payment._recovery_command(_closed_path(), "retry-payment")) in out["message"]


def test_a_record_closed_before_it_kept_the_door_s_key_is_asked_about_too(
        given, monkeypatch, capsys):
    record = json.loads(_closed_path().read_text())
    del record["server_identity_key"]
    _closed_path().write_text(json.dumps(record))
    given.status.append(answer(200, SERVED))
    assert _ask_again(given, monkeypatch, capsys)[0] == 0


@ENTRIES
def test_a_refund_taken_in_the_first_time_is_not_asked_again(
        door, monkeypatch, capsys, entry):  # noqa: F811
    kept = {"text": "Hello", "excessRefund": RECEIPT}
    door.paid.append(answer(200, kept))
    assert _run(monkeypatch, capsys, entry, *PAY)[0] == 0 and len(door.imports) == 1
    door.status.append(answer(200, dict(SERVED, answer={"status": 200, "body": kept})))
    code, out, _ = _ask_again(door, monkeypatch, capsys, entry)
    assert code == 0 and len(door.imports) == 1
    assert "3 of the 5 sats paid came back" in out["payment"]["message"]


def test_a_refund_the_door_names_since_is_taken_in(given, monkeypatch, capsys):
    given.status.append(answer(200, dict(SERVED, refund=RECEIPT)))
    code, out, _ = _ask_again(given, monkeypatch, capsys)
    assert code == 0 and len(given.imports) == 1 and out["refund"]["txid"] == RECEIPT["txid"]


def test_an_answer_given_again_that_nobody_reads_names_the_same_command(
        given, monkeypatch, capsys):
    given.status.append(answer(200, SERVED))
    capsys.readouterr()
    disk = _disk()
    assert _stopped_in_place(monkeypatch, "helpers", "retry-payment", str(_closed_path())) == 1
    assert str(payment._recovery_command(_closed_path(), "retry-payment")) in capsys.readouterr().err
    assert _disk() == disk


# --- words --------------------------------------------------------------------------------------

@ENTRIES
@pytest.mark.parametrize("command", ["pay", "retry-payment"])
@pytest.mark.parametrize("lost", [False, True], ids=["", "after a lost send"])
def test_after_an_answer_not_written_out_the_next_run_says_that(
        door, monkeypatch, capsys, entry, command, lost):  # noqa: F811
    door.paid.extend([requests.ConnectionError("lost")] * lost + [answer(200, KEPT)])
    assert _stopped_in_place(monkeypatch, entry, *PAY) == 1
    door.paid.append(REPLAYED)
    door.status.append(answer(200, SERVED))
    code, out, said = _run(monkeypatch, capsys, entry, *_next(command))
    assert code == 0 and out["payment"]["recovered"] == "door_kept_copy"
    assert "did not arrive" not in said and "The first answer was not written out" in said


@ENTRIES
@pytest.mark.parametrize("command", ["pay", "retry-payment"])
def test_after_no_answer_at_all_the_next_run_says_that(
        door, monkeypatch, capsys, entry, command):  # noqa: F811
    door.paid.extend([requests.ConnectionError("lost")] * 10)
    door.status.extend([requests.ConnectionError("lost")] * 30)
    assert _run(monkeypatch, capsys, entry, *PAY)[0] == 1
    door.now[0] = json.loads(_pending().read_text())["created_at"] + 60
    door.paid[:], door.status[:] = [REPLAYED], [answer(200, SERVED)]
    code, out, said = _run(monkeypatch, capsys, entry, *_next(command))
    assert code == 0 and out["payment"]["recovered"] == "door_kept_copy"
    assert "The first answer did not arrive" in said and "not written out" not in said


@ENTRIES
def test_retry_payment_after_a_cut_off_upload_names_the_command_that_finishes_it(
        door, storage, monkeypatch, capsys, entry):  # noqa: F811
    door.paid.append(_paid())
    storage.outcomes.append(500)
    assert _run(monkeypatch, capsys, entry, *storage.argv)[0] == 1
    printed = payment.PENDING_DIR / (json.loads(_closed_path().read_text())["request_id"] + ".json")
    command = str(payment._recovery_command(_closed_path(), "retry-upload"))
    for path in (printed, _closed_path()):          # the path `upload` printed first, and its own
        code, out, said = _run(monkeypatch, capsys, entry, "retry-payment", str(path))
        assert code == 1 and command in said
        assert out["upload"] == {"record": str(_closed_path()), "command": command}
    assert _run(monkeypatch, capsys, entry, "retry-upload", str(_closed_path()))[0] == 0
    code, _, said = _run(monkeypatch, capsys, entry, "retry-payment", str(printed))
    assert code == 1 and command in said and len(door.actions) == 1


def test_import_refund_names_each_of_two_refunds_refused(wallet, monkeypatch, capsys):  # noqa: F811
    _both_wait(wallet, monkeypatch, capsys)
    wallet.refuses = {FIRST, OTHER}
    code, _, said = _run(monkeypatch, capsys, "helpers", "import-refund", str(_pending()))
    assert code == 1 and f"did not take in the refunds {FIRST} and {OTHER}" in said
    assert "the refund " not in said
