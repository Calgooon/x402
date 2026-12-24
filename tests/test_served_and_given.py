"""1.1.10, each through both entry points.

A SERVED CALL SAYS IT WAS SERVED: an answer below 400 handed over closes its record as
``delivered``, and a refund beside it is said as how many of the satoshis paid came back;
``refunded`` is a request that was not served and whose payment came back.  A record an
older version closed with the old word is read the same way.

AN ANSWER COUNTS AS GIVEN ONCE IT IS WRITTEN: the record closes after the answer is on
stdout.  A run stopped before that leaves the record open, and the next command goes on
from that same payment.

And the small ones: a link the status route's ``owed`` names is kept, a link of an
unsigned answer is not.  The same faked door as tests/test_payment_status.py.
"""
from __future__ import annotations

import json
import logging
import sys

import pytest
import requests

from conftest import SERVER_KEY, FakeResponse, atomic_tx
from lib import payment, upload
from test_every_ending import _main
from test_paid_upload_unfinished import (ENTRIES, _closed_path, _paid, _run,
                                         storage)  # noqa: F401  (the fixture)
from test_payment_status import (JOB, KEPT, NOT_KNOWN, RECEIPT, SERVED, SERVER, TXID, URL,
                                 _closed, _open, answer, door)  # noqa: F401  (the fixture)
from test_payment_status_fold import _refusing_wallet

BODY = '{"input": "hello"}'
PAY = ["pay", "POST", URL, BODY]
REPLAYED = answer(409, {"code": "ERR_PAYMENT_REPLAYED"})
BESIDE_BEEF, BESIDE_TXID = atomic_tx(b"beside")
BESIDE = dict(RECEIPT, transaction=BESIDE_BEEF, txid=BESIDE_TXID, satoshis=1)


def _pending():
    return payment.PENDING_DIR / f"{TXID}.json"


def _record():
    """The payment's one record (a refund saved in a file of its own is none)."""
    ((where, record),) = [("open", r) for r in _open(None) if "refund_txid" not in r] + [
        ("closed", r) for r in _closed(None)]
    return where, record


# --- a served call says it was served ---------------------------------------------------

# How a served call gets a refund of 3 of the 5 satoshis paid: (the paid answers, the
# status route's).  And how much came back, as the message says it.
PART_BACK = {
    "in the answer": ([answer(200, {"text": "Hello", "excessRefund": RECEIPT})], [], 3),
    "in the kept answer": ([REPLAYED], [answer(200, dict(SERVED, answer={
        "status": 200, "body": {"text": "Hello", "excessRefund": RECEIPT}}))], 3),
    "beside the kept answer": ([REPLAYED], [answer(200, dict(SERVED, refund=RECEIPT))], 3),
    "beside a job": ([REPLAYED], [answer(200, dict(JOB, refund=RECEIPT))], 3),
    "in the kept answer and beside it": ([REPLAYED], [answer(200, dict(
        SERVED, refund=BESIDE, answer={"status": 200, "body": {"refund": RECEIPT}}))], 4),
}


@ENTRIES
@pytest.mark.parametrize("how", PART_BACK)
def test_a_served_call_with_a_part_back_says_served_and_how_much_came_back(
        door, monkeypatch, capsys, entry, how):  # noqa: F811
    paid, status, back = PART_BACK[how]
    door.paid.extend(paid)
    door.status.extend(status)
    code, out, _ = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 0 and out["payment"]["state"] == "delivered"
    assert out["payment"]["message"].startswith(
        f"The request was served, and {back} of the 5 sats paid came back as a refund; "
        "record closed")
    assert out["refund"]["accepted"] is True and "refunded" not in json.dumps(out["payment"])
    where, record = _record()
    assert (where, record["state"]) == ("closed", "delivered")
    # What a later command says of the record.
    code, out, said = _run(monkeypatch, capsys, entry, "retry-payment", str(_closed_path()))
    assert code == 1 and "is closed (delivered)" in said and "served the request" in said
    assert f"{back} of the 5 sats paid came back" in said and "will make a new payment" in said
    # Settled, as before: asking again is a new purchase.
    door.quotes, door.txids = 1, ["34" * 32]
    door.paid.append(answer(200, {"ok": True}))
    assert _run(monkeypatch, capsys, entry, *PAY)[0] == 0 and len(door.actions) == 2


@ENTRIES
def test_a_served_call_with_no_refund_says_served(door, monkeypatch, capsys, entry):  # noqa: F811
    door.paid.append(answer(200, {"ok": True}))
    code, out, _ = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 0 and out["payment"]["state"] == "delivered"
    assert out["payment"]["message"] == "The request was served; record closed"


@ENTRIES
def test_a_request_not_served_whose_payment_came_back_says_refunded(
        door, monkeypatch, capsys, entry):  # noqa: F811
    door.paid.append(answer(500, {"code": "ERR_UPSTREAM", "refund": RECEIPT}))
    _, out, _ = _run(monkeypatch, capsys, entry, *PAY)
    assert out["payment"]["state"] == "refunded"
    assert out["payment"]["message"] == "payment refunded; record closed"
    where, record = _record()
    assert (where, record["state"]) == ("closed", "refunded")


@ENTRIES
def test_a_served_call_whose_refund_waits_says_served(door, monkeypatch, capsys, entry):  # noqa: F811
    _refusing_wallet(monkeypatch)
    door.paid.append(answer(200, {"text": "Hello", "excessRefund": RECEIPT}))
    code, out, _ = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 0 and out["payment"]["message"].startswith("The request was served; ")
    assert "import-refund" in out["refund"]["command"] and len(_open(None)) == 1


@pytest.mark.parametrize("sats", [None, True, -1])
def test_a_refund_whose_satoshis_are_no_number_is_said_without_one(door, sats):  # noqa: F811
    door.paid.append(answer(200, {"excessRefund": dict(RECEIPT, satoshis=sats)}))
    result = payment.paid_request("POST", URL, body=BODY)
    assert result.refund_result["accepted"] and result.payment_state["message"] == (
        "The request was served, and a refund came back; record closed")


# A record 1.1.9 or 1.1.8 closed as "refunded": what it was closed on, and how it is read.
OLD = {
    "1.1.8, served": (dict(closed_status=200), "delivered"),
    "served, after a stop": (dict(closed_status=200, door_status={
        "state": "unconfirmed", "status": 200, "why": "status_said"}), "delivered"),
    "the route's served": (dict(closed_status=200, door_status={
        "state": "served", "status": 200}), "delivered"),
    "the route's job": (dict(closed_status=200, door_status={
        "state": "job", "status": 200}), "delivered"),
    "not served": (dict(closed_status=500), "refunded"),
    "the route's refunded": (dict(closed_status=200, door_status={
        "state": "refunded", "status": 200}), "refunded"),
    "the owed link's": (dict(closed_status=200, door_status={
        "state": "unconfirmed", "status": 200}), "refunded"),
    "no status kept": ({}, "refunded"),
}


@ENTRIES
@pytest.mark.parametrize("old", OLD)
def test_a_record_an_older_version_closed_with_the_old_word_is_read_rightly(
        door, monkeypatch, capsys, entry, old):  # noqa: F811
    more, read = OLD[old]
    door.paid.append(answer(200, {"ok": True}))
    assert _run(monkeypatch, capsys, entry, *PAY)[0] == 0
    record = json.loads(_closed_path().read_text())
    for key in ("closed_status", "refunds"):
        record.pop(key, None)
    _closed_path().write_text(json.dumps({**record, "state": "refunded", **more}))
    code, _, said = _run(monkeypatch, capsys, entry, "retry-payment", str(_closed_path()))
    assert code == 1 and f"is closed ({read})" in said
    assert ("served the request" in said) == (read == "delivered")
    assert ("answered with a refund" in said) == (read == "refunded")
    # The same decision whatever the word: a new purchase.
    assert payment.earlier_answer(json.loads(_closed_path().read_text()), door.now[0],
                                  None) == (payment.IGNORE, "closed")


# --- an answer counts as given once it is written ------------------------------------------

class Stops:
    """A stdout whose ``at``-th write does not happen: it fails, or the run is stopped
    there.  ``disk``: the payment's record as a stop at that moment leaves it."""
    encoding = "utf-8"

    def __init__(self, how, at=1):
        self.how, self.left, self.disk = how, at, []

    def write(self, text):
        self.left -= 1
        if self.left > 0:
            return
        self.disk.append((_pending().read_text() if _pending().is_file() else None,
                          _closed_path().is_file()))
        raise self.how

    def flush(self):
        pass


HOW = {"the write fails": OSError(28, "No space left on device"),
       "the reader is gone": BrokenPipeError(32, "Broken pipe"),
       "the run is stopped": KeyboardInterrupt()}
# What the door answers the paid call with, and its status route: a served answer each way.
ANSWERS = {
    "the paid answer": ([answer(200, KEPT)], []),
    "with a part back": ([answer(200, dict(KEPT, excessRefund=RECEIPT))], []),
    "the kept copy": ([REPLAYED], [answer(200, SERVED)]),
    "the kept copy, a refund beside it": ([REPLAYED], [answer(200, dict(SERVED, refund=RECEIPT))]),
}
TITLE = KEPT["result"]["title"]


def _stopped(door, monkeypatch, entry, how, *argv, at=1):  # noqa: F811
    stdout = Stops(HOW[how], at)
    with monkeypatch.context() as broken:
        broken.setattr(sys, "stdout", stdout)
        try:
            assert _main(broken, entry, *argv) != 0
        except (OSError, KeyboardInterrupt):
            pass                                # the error object had nowhere to go either
    return stdout.disk[0]


def _next(command):
    return PAY if command == "pay" else ["retry-payment", str(_pending())]


@ENTRIES
@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("which", ANSWERS)
@pytest.mark.parametrize("command", ["pay", "retry-payment"])
@pytest.mark.parametrize("late", [0, 3600])
def test_an_answer_not_written_leaves_its_record_open_and_the_next_command_gives_it(
        door, monkeypatch, capsys, entry, how, which, command, late):  # noqa: F811
    paid, status = ANSWERS[which]
    door.paid.extend(paid)
    door.status.extend(status)
    disk, closed = _stopped(door, monkeypatch, entry, how, *PAY)
    assert disk is not None and not closed          # as a kill at that moment leaves it
    where, record = _record()
    assert where == "open" and record["state"] == "presenting"
    assert {"payment", "body", "headers", "txid"} <= set(record)
    assert "Witness" not in disk                    # the answer was held in memory only
    # The next command: the door's kept copy, and no payment.
    door.now[0] += late
    door.quotes = 1                                 # a price would be given if asked
    door.paid[:] = [REPLAYED] * 2
    door.status[:] = [answer(200, dict(SERVED, answer={"status": 200, "body": paid[0][1]})
                             if which == "with a part back" else dict(SERVED))]
    code, out, said = _run(monkeypatch, capsys, entry, *_next(command))
    assert code == 0 and TITLE in said and len(door.actions) == 1
    assert _record()[0] == "closed" and len(door.imports) == ("part" in which or "beside" in which)
    if door.imports:                                # what came back is still said
        assert "3 of the 5 sats paid came back" in out["payment"]["message"]


@ENTRIES
@pytest.mark.parametrize("command", ["pay", "retry-payment"])
def test_at_a_door_with_no_status_route_the_same_payment_is_presented_and_none_is_made(
        door, monkeypatch, capsys, entry, command):  # noqa: F811
    door.manifest = None
    door.paid.append(answer(200, KEPT))
    _stopped(door, monkeypatch, entry, "the run is stopped", *PAY)
    door.quotes = 1
    door.paid.append(answer(200, KEPT))             # a door that answers it again
    code, _, said = _run(monkeypatch, capsys, entry, *_next(command))
    assert code == 0 and TITLE in said and len(door.actions) == 1
    assert len(set(door.payments_presented())) == 1 and _record()[0] == "closed"


@ENTRIES
def test_a_door_that_answers_neither_way_stops_with_no_payment(
        door, monkeypatch, capsys, entry):  # noqa: F811
    door.manifest = None
    door.paid.append(answer(200, KEPT))
    _stopped(door, monkeypatch, entry, "the run is stopped", *PAY)
    door.quotes = 9
    door.paid.extend([REPLAYED] * 2)
    for _ in range(2):
        assert _run(monkeypatch, capsys, entry, *PAY)[0] == 1
        assert len(door.actions) == 1 and _record()[0] == "open"


def test_an_answer_whose_outcome_was_not_written_is_not_given(door, monkeypatch, capsys):  # noqa: F811
    """`cli.py` writes the answer's body, then the payment's outcome."""
    door.paid.append(answer(200, KEPT))
    disk, closed = _stopped(door, monkeypatch, "cli", "the write fails", *PAY, at=2)
    assert disk is not None and not closed and _record()[0] == "open"


@ENTRIES
def test_retry_payment_s_answer_not_written_is_not_given_either(
        door, monkeypatch, capsys, entry):  # noqa: F811
    door.paid.append(answer(200, KEPT))
    _stopped(door, monkeypatch, entry, "the run is stopped", *PAY)
    for _ in range(2):
        door.paid[:], door.status[:] = [REPLAYED], [answer(200, SERVED)]
        _, closed = _stopped(door, monkeypatch, entry, "the write fails", *_next("retry-payment"))
        assert not closed and _record()[0] == "open"
    door.paid[:], door.status[:] = [REPLAYED], [answer(200, SERVED)]
    code, _, said = _run(monkeypatch, capsys, entry, *_next("retry-payment"))
    assert code == 0 and TITLE in said and _record()[0] == "closed" and len(door.actions) == 1


@ENTRIES
@pytest.mark.parametrize("where", ["in the answer", "beside the kept copy"])
@pytest.mark.parametrize("then", ["takes it in", "refuses it", "takes it in, the answer without it"])
@pytest.mark.parametrize("command", ["pay", "retry-payment"])
def test_an_answer_not_written_whose_refund_waits_is_given_and_the_refund_is_kept(
        door, monkeypatch, capsys, entry, where, then, command):  # noqa: F811
    paid = [answer(200, dict(KEPT, excessRefund=RECEIPT))] if "answer" in where else [REPLAYED]
    status = answer(200, dict(SERVED, refund=RECEIPT))
    door.paid.extend(paid)
    door.status.append(status)
    with monkeypatch.context() as refusing:
        _refusing_wallet(refusing)
        disk, closed = _stopped(door, refusing, entry, "the run is stopped", *PAY)
        assert not closed and "response" in json.loads(disk)    # the refund is on disk
    if then == "refuses it":
        _refusing_wallet(monkeypatch)
    door.quotes = 1
    door.paid[:] = [REPLAYED] * 2
    door.status[:] = [answer(200, SERVED) if "without" in then else status]
    code, out, said = _run(monkeypatch, capsys, entry, *_next(command))
    assert code == 0 and TITLE in said and len(door.actions) == 1
    place, record = _record()
    if then == "refuses it":
        assert place == "open" and "response" in record and "ungiven" not in record
        assert "import-refund" in out["refund"]["command"]
        # Given now: the same request is a new purchase, its refund's command said first.
        door.txids = ["34" * 32]
        door.paid[:] = [answer(200, {"ok": True})]
        _, _, said = _run(monkeypatch, capsys, entry, *PAY)
        assert len(door.actions) == 2 and said.index("import-refund") < said.index("Paying ")
    else:
        assert place == "closed" and len(door.imports) == 1


@ENTRIES
def test_while_the_answer_is_being_written_another_run_does_not_take_the_record(
        door, monkeypatch, capsys, entry):  # noqa: F811
    seen = []

    class Watches(Stops):
        def write(self, text):
            lock = payment._RecordLock(json.loads(_pending().read_text())["request_id"])
            seen.append(lock.acquire())
            lock.release()
    door.paid.append(answer(200, KEPT))
    with monkeypatch.context() as watched:
        watched.setattr(sys, "stdout", Watches(None))
        assert _main(watched, entry, *PAY) == 0
    assert seen and not any(seen)
    assert _record()[0] == "closed" and not list((payment.PENDING_DIR.parent / "locks").iterdir())


def test_a_program_that_calls_the_library_has_the_answer_when_the_call_returns(door):  # noqa: F811
    door.paid.append(answer(200, KEPT))
    payment.paid_request("POST", URL, body=BODY)
    assert _record()[0] == "closed"


# --- the small ones ---------------------------------------------------------------------

@ENTRIES
def test_a_link_the_route_s_owed_names_is_kept_when_no_later_answer_comes(
        door, monkeypatch, capsys, entry):  # noqa: F811
    link = "/owed/paid" + TXID
    door.paid.append(REPLAYED)
    door.status.extend([answer(503, {"txid": TXID, "state": "owed", "owed_url": link})]
                       + [answer(502, None, signed=False)] * 30)
    code, out, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 1 and out["refund_links"] == {"owed_url": SERVER + link}
    assert SERVER + link in said and _open(None)[0]["door_routes"]["owed_url"] == SERVER + link


@ENTRIES
def test_a_link_of_an_unsigned_answer_to_the_payment_presented_again_is_not_kept(
        door, monkeypatch, capsys, entry):  # noqa: F811
    link = "/owed/unsigned" + TXID
    door.paid.extend([REPLAYED, answer(500, {"code": "ERR_UPSTREAM", "owed_url": link},
                                       signed=False)])
    door.status.extend([answer(404, NOT_KNOWN)]
                       + [answer(503, {"txid": TXID, "state": "unavailable"})] * 30)
    code, out, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 1 and len(door.payments_presented()) == 2
    assert link not in said and "refund_links" not in out
    assert "owed_url" not in (_open(None)[0].get("door_routes") or {})


@pytest.mark.parametrize("error", [requests.ConnectionError("dropped"), KeyboardInterrupt()])
def test_the_http_library_s_log_is_restored_when_the_send_raises(
        door, storage, monkeypatch, capsys, error):  # noqa: F811
    library = logging.getLogger("urllib3")
    before = library.level
    try:
        library.setLevel(logging.INFO)
        during = []

        def put(url, **kwargs):
            during.append(library.level)
            raise error
        monkeypatch.setattr(requests, "put", put)
        door.paid.append(_paid())
        with pytest.raises(upload.UploadError):
            upload.do_upload(str(storage.file), SERVER, verify=False)
        assert during == [logging.CRITICAL + 1] and library.level == logging.INFO
    finally:
        library.setLevel(before)


@ENTRIES
def test_escapes_in_storage_s_message_are_undone_before_the_address_is_left_out(
        door, storage, monkeypatch, capsys, entry):  # noqa: F811
    slot = _paid()
    url = slot[1]["uploadURL"]
    refused = FakeResponse(403)
    refused.text = ("<Error><Code>Denied</Code><Message>No PUT at "
                    f"{url.replace('&', '&amp;')} now</Message></Error>")
    door.paid.append(slot)
    storage.outcomes.append(refused)
    code, _, said = _run(monkeypatch, capsys, entry, *storage.argv)
    assert code == 1 and "now" in said and "&amp;" not in said
    for part in url.split("?", 1)[1].split("&"):
        assert part not in said
