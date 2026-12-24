"""Three rules of 1.1.9, each through both entry points.

`not_known` while the price is open: the same payment is presented again first, once,
then the door is asked each minute within ``BOUNDS``; the operator is named only after
that, beside the command that asks again; no new payment is ever made.  An expired
place's file is found only by its own bytes.  An upload's record is never deleted
because it could not be closed.  And two small ones: the signed address is in no log
line, and a result is given only once it is written.

The same faked door as tests/test_payment_status.py.  No socket is reached.
"""
from __future__ import annotations

import json
import logging
import re
import sys
from pathlib import Path

import pytest
import requests

from conftest import FakeResponse, FileResponse
from lib import payment, payment_status
from test_paid_upload_unfinished import (ENTRIES, LIVES, NO_PLACE, STORAGE, _closed_path, _paid,
                                         _run, storage)  # noqa: F401  (the fixture)
from test_payment_status import (KEPT, NOT_KNOWN, RECEIPT, SERVED, TXID, URL, _closed, _open,
                                 answer, door)  # noqa: F401  (the fixture)

BODY = '{"input": "hello"}'
PAY = ["pay", "POST", URL, BODY]
REPLAYED = answer(409, {"code": "ERR_PAYMENT_REPLAYED"})
UNKNOWN = answer(404, NOT_KNOWN)
# The questions a run of `not_known` has: one a minute, inside the bounds that were there.
MINUTES = int(payment_status.BOUNDS.seconds // payment_status.BOUNDS.not_known_wait)


def _pending():
    return payment.PENDING_DIR / f"{TXID}.json"


class Slow(list):
    """A queue of the door's answers, each taking ``seconds`` of the clock to come."""

    def __init__(self, door, seconds, items):  # noqa: F811
        super().__init__(items)
        self.door, self.seconds = door, seconds

    def pop(self, index=-1):
        self.door.now[0] += self.seconds
        return super().pop(index)


# --- `not_known` ---------------------------------------------------------------------------

@ENTRIES
def test_not_known_while_the_price_is_open_presents_the_same_payment_before_any_wait(
        door, monkeypatch, capsys, entry):  # noqa: F811
    """Four sends that each took a minute and brought no answer: 43 seconds are left."""
    door.paid = Slow(door, 60, [requests.ConnectionError("lost")] * 4)
    door.paid.append(answer(200, {"ok": "served"}))
    door.status.extend([UNKNOWN] * 30)
    code, _, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 0 and "served" in said and "operator" not in said
    presented = door.payments_presented()
    assert len(presented) == 5 and len(set(presented)) == 1
    assert 60 not in door.sleeps and len(door.asked()) == 1 and len(door.actions) == 1
    assert _open(door) == [] and _closed(door)[0]["state"] == "delivered"


AGAIN = {
    "refused": REPLAYED,
    "refused as expired": answer(400, {"code": "ERR_QUOTE_EXPIRED"}),
    "unavailable": answer(503, {"code": "ERR_PAYMENT_UNAVAILABLE", "retryable": True}),
    "no answer": requests.ConnectionError("lost"),
    "unsigned": answer(502, None, signed=False),
}


@ENTRIES
@pytest.mark.parametrize("again", AGAIN)
def test_not_known_goes_on_asking_each_minute_until_the_door_knows(
        door, monkeypatch, capsys, entry, again):  # noqa: F811
    door.paid.extend([REPLAYED, AGAIN[again]])
    door.status.extend([UNKNOWN] * 5 + [answer(200, SERVED)])
    code, _, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 0 and KEPT["result"]["title"] in said
    assert door.sleeps.count(60) == 5 and len(door.asked()) == 6
    assert len(door.payments_presented()) == 2 and len(door.actions) == 1


@ENTRIES
def test_not_known_to_the_end_of_the_bounds_names_the_operator_and_the_command(
        door, monkeypatch, capsys, entry):  # noqa: F811
    door.paid.extend([REPLAYED, REPLAYED])
    door.status.extend([UNKNOWN] * 30)
    code, out, said = _run(monkeypatch, capsys, entry, *PAY)
    command = str(payment._recovery_command(_pending(), "retry-payment"))
    stop = out["message"] if entry == "helpers" else said[said.index("Payment error: "):]
    assert code == 1 and "operator" in stop and command in stop and command + "." not in stop
    assert f"answered {MINUTES} times" in stop
    assert len(door.asked()) == MINUTES and door.now[0] - 1000 < payment_status.BOUNDS.seconds
    (record,) = _open(door)
    assert record["state"] == "presenting" and _closed(door) == []
    # The command it names finds the answer, and presents nothing after the price.
    door.status[:] = [answer(200, SERVED)]
    code, _, said = _run(monkeypatch, capsys, entry, "retry-payment", str(_pending()))
    assert code == 0 and KEPT["result"]["title"] in said
    assert len(door.payments_presented()) == 2 and len(door.actions) == 1


@ENTRIES
def test_not_known_with_the_bounds_spent_on_one_answer_does_not_name_the_operator(
        door, monkeypatch, capsys, entry):  # noqa: F811
    """The one more send took the whole time: the door has said it once, not for minutes."""
    door.paid.append(REPLAYED)
    door.status.append(UNKNOWN)

    def slow(record, path):
        door.now[0] += 900
        return None
    monkeypatch.setattr(payment, "_present_again", slow)
    code, _, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 1 and "retry-payment" in said and "'s operator" not in said
    assert len(_open(door)) == 1


THEN = {
    "pay again": PAY,
    "retry-payment": ["retry-payment"],
}


@ENTRIES
@pytest.mark.parametrize("then", THEN)
@pytest.mark.parametrize("late", [0, 3600])
@pytest.mark.parametrize("again", AGAIN)
def test_no_sequence_of_not_known_makes_a_new_payment(
        door, monkeypatch, capsys, entry, then, late, again):  # noqa: F811
    door.quotes = 9                                     # a price would be given if asked
    door.paid.extend([REPLAYED] + [AGAIN[again]] * 9)
    door.status.extend([UNKNOWN] * 99)
    for argv in (PAY, THEN[then], THEN[then]):
        argv = argv + [str(_pending())] if argv[0] == "retry-payment" else argv
        code, _, _ = _run(monkeypatch, capsys, entry, *argv)
        assert code == 1 and len(door.actions) == 1
        door.now[0] += late
        assert len(_open(door)) == 1 and _closed(door) == []
    # Once at first, and once more on `not_known`; after the price, nothing.
    assert len(door.payments_presented()) == 2


# --- an expired place's file ----------------------------------------------------------------

NOT_THE_FILE = {
    "another page": b"<html>welcome</html>",
    "bytes of the same size": b"world",
    "the file and more": b"hello" + b"!" * 4000,
    "a part of it": b"hell",
    "nothing": b"",
    "the file, with an error": b"hello",
}


@ENTRIES
@pytest.mark.parametrize("again", ["upload", "retry-upload"])
@pytest.mark.parametrize("page", NOT_THE_FILE)
def test_an_address_that_serves_other_bytes_is_not_the_file(
        door, storage, monkeypatch, capsys, entry, again, page):  # noqa: F811
    door.paid.append(_paid())
    storage.outcomes.append(requests.ConnectionError("dropped"))
    assert _run(monkeypatch, capsys, entry, *storage.argv)[0] == 1
    door.now[0] = 1000 + LIVES
    served = storage.gets[STORAGE] = FileResponse(
        NOT_THE_FILE[page], 404 if page == "the file, with an error" else 200)
    code, out, said = _run(monkeypatch, capsys, entry, "retry-upload", str(_closed_path()))
    assert code == 1 and out.get("status") != "success"
    assert "expired at 1970-01-08" in said and "a new `upload` is a new purchase" in said
    assert served.read <= 5 + served.piece              # nothing is read past its size
    assert "stored_at" not in json.loads(_closed_path().read_text())["upload"]
    if again == "upload":
        door.quotes, door.txids = 1, ["34" * 32]
        door.paid.append(_paid(STORAGE + "?X-Amz-Signature=5ec7e7"))
        assert _run(monkeypatch, capsys, entry, *storage.argv)[0] == 0
        assert len(door.actions) == 2 and len(storage.puts) == 2


# --- a record that cannot be closed -----------------------------------------------------------

def _unclosable(monkeypatch, how):
    """The closed record cannot be written: its folder cannot be made, or the file."""
    if how == "the folder":
        blocked = payment._closed_dir()
        blocked.parent.mkdir(parents=True, exist_ok=True)
        blocked.write_text("a file is in its way")
        return
    save = payment._save_pending

    def fails(record, path=None):
        if path is not None and path.parent == payment._closed_dir():
            raise OSError(28, "No space left on device")
        return save(record, path)
    monkeypatch.setattr(payment, "_save_pending", fails)


def _named_records(out, said):
    """Every record file an ending names, on stdout and in its message."""
    named = {out[key]["record"] for key in ("upload",) if out.get(key)}
    named |= {out["record"]} if out.get("record") else set()
    return named | set(re.findall(r"[^\s\"',;()]*/(?:pending|closed)/[0-9a-f]{64}\.json", said))


HOW = pytest.mark.parametrize("how", ["the folder", "the file"])


@ENTRIES
@HOW
@pytest.mark.parametrize("again", ["upload", "retry-upload"])
def test_an_upload_s_record_that_cannot_be_closed_keeps_its_place(
        door, storage, monkeypatch, capsys, entry, how, again):  # noqa: F811
    _unclosable(monkeypatch, how)
    door.paid.append(_paid())
    storage.outcomes.append(requests.ConnectionError("dropped"))
    code, out, said = _run(monkeypatch, capsys, entry, *storage.argv)
    assert code == 1 and _pending().is_file()
    assert out["upload"] == {"record": str(_pending()), "command": str(
        payment._recovery_command(_pending(), "retry-upload"))}
    last = said[said.index("PUT to storage"):]
    named = _named_records(out, last)
    assert named == {str(_pending())}
    kept = json.loads(Path(out["upload"]["record"]).read_text())
    assert kept["upload"]["uploadURL"] == _paid()[1]["uploadURL"]
    # The same upload, or the command, sends the file there and pays nothing.
    argv = storage.argv if again == "upload" else ["retry-upload", str(_pending())]
    code, out, said = _run(monkeypatch, capsys, entry, *argv)
    assert code == 0 and out["publicURL"] == STORAGE and Path(out["record"]).is_file()
    assert len(door.actions) == 1 and len(storage.puts) == 2
    assert "5ec7e7" not in said + _pending().read_text()
    # Given: the next one is a new purchase, as after any answer.
    door.quotes, door.txids = 1, ["34" * 32]
    door.paid.append(_paid())
    assert _run(monkeypatch, capsys, entry, *storage.argv)[0] == 0
    assert len(door.actions) == 2


@ENTRIES
@HOW
def test_a_stored_file_s_result_outlives_a_record_that_cannot_be_closed(
        door, storage, monkeypatch, capsys, entry, how):  # noqa: F811
    import test_payment_status
    _unclosable(monkeypatch, how)
    door.paid.append(_paid())
    storage.gets[test_payment_status.MANIFEST] = KeyboardInterrupt()
    code, out, said = _run(monkeypatch, capsys, entry, *storage.argv)
    assert code == 0 and _named_records(out, said[said.index('"status"'):]) == {str(_pending())}
    assert Path(out["upload"]["record"]).is_file()
    storage.gets = {}
    code, out, _ = _run(monkeypatch, capsys, entry, "retry-upload", out["upload"]["record"])
    assert code == 0 and out["publicURL"] == STORAGE
    assert len(door.actions) == 1 and len(storage.puts) == 1


@ENTRIES
@HOW
@pytest.mark.parametrize("body", NO_PLACE)
def test_a_paid_answer_naming_no_place_still_stops_when_its_record_cannot_be_closed(
        door, storage, monkeypatch, capsys, entry, how, body):  # noqa: F811
    _unclosable(monkeypatch, how)
    door.paid.append(NO_PLACE[body])
    door.quotes = 0
    for _ in range(2):
        code, out, said = _run(monkeypatch, capsys, entry, *storage.argv)
        assert code == 1 and out["upload"] == {"record": str(_pending()), "command": None}
        assert Path(out["upload"]["record"]).is_file()
        assert "named no place to put the file" in said and len(door.actions) == 1
        door.quotes = 1


@ENTRIES
@HOW
def test_a_record_that_cannot_be_written_anywhere_is_not_deleted(
        door, storage, monkeypatch, capsys, entry, how):  # noqa: F811
    """Neither folder takes the record once the door has answered: the one written before
    the send stays, and the same upload goes on from that payment."""
    _unclosable(monkeypatch, how)
    save, answered = payment._save_pending, []

    def full(record, path=None):
        if answered:
            raise OSError(28, "No space left on device")
        return save(record, path)
    monkeypatch.setattr(payment, "_save_pending", full)
    close = payment._close_record

    def closing(*args, **kwargs):
        answered.append(True)
        return close(*args, **kwargs)
    monkeypatch.setattr(payment, "_close_record", closing)
    door.paid.append(_paid())
    storage.outcomes.append(500)
    code, _, said = _run(monkeypatch, capsys, entry, *storage.argv)
    assert code == 1 and _pending().is_file() and TXID in said
    answered.clear()
    door.paid.append(_paid())
    code, _, _ = _run(monkeypatch, capsys, entry, *storage.argv)
    assert code == 0 and len(door.actions) == 1


@ENTRIES
@HOW
def test_a_record_with_no_upload_that_cannot_be_closed_ends_as_before(
        door, monkeypatch, capsys, entry, how):  # noqa: F811
    _unclosable(monkeypatch, how)
    door.paid.append(answer(200, {"ok": True}))
    code, _, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 0 and "Could not close payment record" in said and _open(door) == []


# --- the small rules ------------------------------------------------------------------------

def test_the_signed_address_is_in_no_log_line(door, storage, monkeypatch, capsys):  # noqa: F811
    """`-v`: the HTTP library's own debug line holds the whole address it was given."""
    door.paid.append(_paid())

    def put(url, **kwargs):
        logging.getLogger("urllib3.connectionpool").debug(
            '%s://%s:%s "%s %s %s" %s %s', "https", "storage", 443, "PUT", url, "HTTP/1.1", 200, 0)
        return FakeResponse(200)
    monkeypatch.setattr(requests, "put", put)
    root = logging.getLogger()
    level = root.level
    try:
        code, _, said = _run(monkeypatch, capsys, "cli", "-v", *storage.argv)
    finally:
        root.setLevel(level)
    assert code == 0 and "DEBUG" in said and "5ec7e7" not in said


class _Broken:
    """A stdout that takes nothing."""
    encoding = "utf-8"

    def write(self, text):
        raise OSError(28, "No space left on device")

    def flush(self):
        pass


@ENTRIES
@pytest.mark.parametrize("command", ["upload", "retry-upload"])
def test_a_result_that_could_not_be_written_is_not_given(
        door, storage, monkeypatch, capsys, entry, command):  # noqa: F811
    from test_every_ending import _main
    door.paid.append(_paid())
    argv = storage.argv
    if command == "retry-upload":
        storage.outcomes.append(500)
        assert _run(monkeypatch, capsys, entry, *argv)[0] == 1
        argv = ["retry-upload", str(_closed_path())]
    with monkeypatch.context() as broken:
        broken.setattr(sys, "stdout", _Broken())
        try:
            assert _main(broken, entry, *argv) != 0
        except OSError:
            pass                                        # the error object had nowhere to go
    assert "given_at" not in json.loads(_closed_path().read_text())["upload"]
    puts = len(storage.puts)
    code, out, _ = _run(monkeypatch, capsys, entry, *storage.argv)
    assert code == 0 and out["publicURL"] == STORAGE
    assert len(storage.puts) == puts and len(door.actions) == 1


@ENTRIES
@pytest.mark.parametrize("wallet", ["takes it in", "refuses it"])
def test_a_refund_beside_a_paid_answer_naming_no_place_makes_the_next_upload_a_purchase(
        door, storage, monkeypatch, capsys, entry, wallet):  # noqa: F811
    from test_payment_status_fold import _refusing_wallet
    if wallet == "refuses it":
        _refusing_wallet(monkeypatch)
    door.paid.append(answer(200, {"status": "success", "refund": RECEIPT}))
    assert _run(monkeypatch, capsys, entry, *storage.argv)[0] == 1
    door.quotes, door.txids = 1, ["34" * 32]
    door.paid.append(_paid())
    code, _, said = _run(monkeypatch, capsys, entry, *storage.argv)
    assert code == 0 and len(door.actions) == 2
    if wallet == "refuses it":
        assert said.index("import-refund") < said.index("Paying ")
