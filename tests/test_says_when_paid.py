"""1.1.14: an answer to an earlier payment says when that payment was made.

Every answer whose payment another run made carries ``paid_at`` (the record's own
``created_at``, UTC) and ``paid_ago`` (by this machine's clock), and says both in words, on
stdout and on stderr.  An action's report says when the wallet was asked for it.  A run that
pays prints neither.  `retry-payment` given a request sees a run of that request that has not
written its record yet, and gives no answer while it runs.

The same faked door and wallet as tests/test_payment_status.py.  No socket is reached.
"""
from __future__ import annotations

import json
import os
import signal
import sys

import pytest
import requests

from lib import payment
from lib.channels import _write as WRITE
from test_action_and_kept_copy import (ACTION, LATE, SECOND, _execute, _files,
                                       asked)  # noqa: F401  (the fixture)
from test_every_ending import _main
from test_found_by_its_request import REQUEST, _asks_about, _buy
from test_paid_upload_unfinished import ENTRIES, _closed_path, _paid, _run, storage  # noqa: F401
from test_payment_status import KEPT, TXID, answer, door  # noqa: F401  (the fixture)
from test_payment_status_fold import _refusing_wallet
from test_served_and_given import BESIDE, PAY, REPLAYED

# The clock of the first purchase (_buy: a minute after 1000), as every answer says it.
PAID_AT = "1970-01-01T00:17:40Z"
LATER = 7 * 3600 + 12 * 60 + 5
AGO = "7 h 12 min"
CLAUSE = f"his is the answer to the payment made at {PAID_AT}, {AGO} ago"
UNKNOWN = "his is the answer to the payment made at a time not recorded"


def _dated(out, said, clause=CLAUSE):
    assert (out["payment"]["paid_at"], out["payment"]["paid_ago"]) == (PAID_AT, AGO)
    assert clause in out["payment"]["message"]
    assert [line for line in said.splitlines() if line.startswith("T" + clause)], said


def _retry(monkeypatch, capsys, entry, *argv):
    return _run(monkeypatch, capsys, entry, "retry-payment", *argv)


# --- an earlier payment's answer ------------------------------------------------------------------

@ENTRIES
@pytest.mark.parametrize("given", ["the request", "the record's path"])
def test_a_kept_copy_says_when_it_was_paid_for(door, monkeypatch, capsys, entry, given):  # noqa: F811
    _buy(door, monkeypatch, capsys, REQUEST, TXID, KEPT)
    door.now[0] += LATER
    _asks_about(door, monkeypatch, TXID, KEPT)
    code, out, said = _retry(monkeypatch, capsys, entry, *(
        REQUEST if given == "the request" else [str(_closed_path())]))
    assert code == 0 and out["payment"]["txid"] == TXID and len(door.actions) == 1
    assert json.loads(_closed_path().read_text())["created_at"] == 1060
    _dated(out, said)


@ENTRIES
def test_a_record_that_does_not_say_when_is_said_to_be_so(
        door, monkeypatch, capsys, entry):  # noqa: F811
    _buy(door, monkeypatch, capsys, REQUEST, TXID, KEPT)
    record = json.loads(_closed_path().read_text())
    del record["created_at"]
    _closed_path().write_text(json.dumps(record))
    _asks_about(door, monkeypatch, TXID, KEPT)
    code, out, said = _retry(monkeypatch, capsys, entry, *REQUEST)
    assert code == 0 and not {"paid_at", "paid_ago"} & set(out["payment"])
    assert UNKNOWN in out["payment"]["message"] and "T" + UNKNOWN in said


@ENTRIES
@pytest.mark.parametrize("command", ["pay", "retry-payment"])
@pytest.mark.parametrize("left", ["not presented yet", "a saved answer"])
def test_an_open_record_gone_on_with_says_when_it_was_paid_for(
        door, monkeypatch, capsys, entry, command, left):  # noqa: F811
    door.now[0] = 1060
    if left == "a saved answer":                # beside a refund the wallet did not take in
        real_post = requests.post
        _refusing_wallet(monkeypatch)
        door.paid.append(answer(200, {"text": "Hello", "excessRefund": BESIDE}))
        monkeypatch.setattr("lib.channels._write", _no_stdout)
    else:
        door.manifest = {}
        door.paid.extend([requests.ConnectionError("lost")] * 10)
    assert _run(monkeypatch, capsys, entry, *PAY)[0] == 1
    monkeypatch.setattr("lib.channels._write", WRITE)
    if left == "a saved answer":
        monkeypatch.setattr(requests, "post", real_post)
    [path] = payment.PENDING_DIR.glob(f"{TXID}.json")
    record = json.loads(path.read_text())
    path.write_text(json.dumps(dict(record, expires_at=1060 + LATER + 300)))
    door.now[0] = 1060 + LATER
    door.paid[:] = [answer(200, KEPT)]
    code, out, said = _run(monkeypatch, capsys, entry, command, *REQUEST)
    assert code == 0 and out["payment"]["txid"] == TXID and len(door.actions) == 1, said
    _dated(out, said)


def _no_stdout(stream, text):
    if stream is sys.stdout:
        raise OSError("no reader")
    WRITE(stream, text)


@ENTRIES
def test_a_paid_run_that_ends_in_an_earlier_payment_s_kept_copy_says_when(
        door, monkeypatch, capsys, entry):  # noqa: F811
    door.now[0] = 1060
    door.manifest = {}
    door.paid.append(REPLAYED)
    assert _run(monkeypatch, capsys, entry, *PAY)[0] == 1       # left open
    door.now[0] += LATER
    door.manifest = {"capabilities": {"paymentStatus": "/payments/{txid}"}}
    _asks_about(door, monkeypatch, TXID, KEPT)
    code, out, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 0 and len(door.actions) == 1
    _dated(out, said)


@pytest.mark.parametrize("seconds,ago", [
    (0, "0 s"), (14, "14 s"), (59.9, "59 s"), (60, "1 min"), (3599, "59 min"), (3600, "1 h"),
    (LATER, AGO), (86400, "1 d"), (3 * 86400 + 59, "3 d"), (2 * 86400 - 1, "1 d 23 h")])
def test_how_long_ago_is_short_and_plain(door, seconds, ago):  # noqa: F811
    fields, said = payment.paid_when({"created_at": door.now[0] - seconds})
    assert fields["paid_ago"] == ago and said == f"at {fields['paid_at']}, {ago} ago"


def test_a_clock_set_back_since_says_the_time_and_not_how_long_ago(door):  # noqa: F811
    fields, said = payment.paid_when({"created_at": door.now[0] + 60})
    assert fields == {"paid_at": PAID_AT} and said == f"at {PAID_AT}"


# --- an upload's result ---------------------------------------------------------------------------

@ENTRIES
@pytest.mark.parametrize("again", ["retry-upload", "upload"])
@pytest.mark.parametrize("stored", [False, True], ids=["sent now", "stored before"])
def test_an_upload_s_result_given_later_says_when_it_was_paid_for(
        door, storage, monkeypatch, capsys, entry, again, stored):  # noqa: F811
    door.now[0] = 1060
    door.paid.append(_paid())
    storage.outcomes.append(200 if stored else 500)
    if stored:                                  # with no public address: not given whole
        door.manifest = {}
        monkeypatch.setattr("lib.upload._derive_public_url", lambda *args: None)
    code, out, said = _run(monkeypatch, capsys, entry, *storage.argv)
    assert "paid_at" not in out and "is the answer to the payment" not in said
    door.now[0] += LATER
    argv = storage.argv if again == "upload" else [again, str(_closed_path())]
    code, out, said = _run(monkeypatch, capsys, entry, *argv)
    assert code == 0 and len(door.actions) == 1, said
    assert (out["paid_at"], out["paid_ago"]) == (PAID_AT, AGO)
    assert out["message"].startswith("T" + CLAUSE) and out["message"].count(CLAUSE) == 1


# --- an action ------------------------------------------------------------------------------------

@ENTRIES
@pytest.mark.parametrize("ends", ["sent", "not sent", "not known"])
def test_an_action_s_report_says_when_the_wallet_was_asked(
        asked, door, monkeypatch, capsys, entry, ends):  # noqa: F811
    asked.how = {"sent": {"txid": TXID}, "not known": LATE,
                 "not sent": requests.ConnectionError("refused")}[ends]
    door.now[0] = 1060
    code, out, said = _execute(monkeypatch, capsys)
    assert "paid_at" not in out and "ago" not in said
    door.now[0] = 1060 + LATER
    asks = [("retry-payment", json.dumps(ACTION)), ("retry-payment", str(
        (_files("pending") + _files("closed"))[0]))]
    if ends != "not sent" and entry == "helpers":
        asks.append(("execute-action", json.dumps(ACTION)))
    for argv in asks:
        code, out, said = _run(monkeypatch, capsys, entry, *argv)
        assert code == 1 and len(asked.waits) == 1
        assert out["action"] == {"txid": TXID if ends == "sent" else None,
                                 "paid_at": PAID_AT, "paid_ago": AGO}
        assert f"asked your wallet for this action at {PAID_AT}, {AGO} ago" in said


# --- a run that pays ------------------------------------------------------------------------------

@ENTRIES
def test_a_run_that_pays_says_no_such_time(door, monkeypatch, capsys, entry):  # noqa: F811
    """Its whole ``payment`` object, member by member in order, is the one it has always had."""
    _buy(door, monkeypatch, capsys, REQUEST, SECOND, KEPT)      # an earlier purchase
    door.now[0] += LATER
    door.quotes, door.txids = 1, [TXID]
    for lost in (False, True):                  # and one whose first answer did not arrive
        door.paid.extend([requests.ConnectionError("lost")] * lost + [answer(200, KEPT)])
        code, out, said = _run(monkeypatch, capsys, entry, *PAY)
        assert code == 0 and "his is the answer to the payment" not in said and "ago" not in said
        assert list(out["payment"]) == [
            "txid", "state", "record", "message", *payment.TRANSPORT_KEYS,
            *(["recovered"] if lost else [])]
        assert out["payment"]["message"] == "The request was served; record closed"
        door.quotes, door.txids = 1, [TXID]


# --- a run in flight ------------------------------------------------------------------------------

class Running:
    """`pay` in a process of its own, stopped where it asks for the 402: before its record."""

    def __init__(self, door, monkeypatch):  # noqa: F811
        there, here = os.pipe()
        self.wait, self.go = os.pipe()
        ask = door._request
        self.pid = os.fork()
        if self.pid:
            os.close(here)
            assert os.read(there, 1) == b"."
            os.close(there)
            return
        try:
            def asked_402(method, url, *args, **kwargs):
                if not door.actions:
                    os.write(here, b".")
                    os.read(self.wait, 1)
                return ask(method, url, *args, **kwargs)
            monkeypatch.setattr(requests, "request", asked_402)
            door.actions.clear()
            os._exit(_main(monkeypatch, "helpers", *PAY))
        finally:
            os._exit(99)

    def goes_on(self):
        os.write(self.go, b".")
        assert os.waitstatus_to_exitcode(os.waitpid(self.pid, 0)[1]) == 0

    def dies(self):
        os.kill(self.pid, signal.SIGKILL)
        os.waitpid(self.pid, 0)


@ENTRIES
@pytest.mark.parametrize("before", [False, True], ids=["never bought", "bought before"])
@pytest.mark.parametrize("ends", ["goes on", "dies"])
def test_a_run_that_has_not_written_its_record_is_seen(
        door, monkeypatch, capsys, entry, before, ends):  # noqa: F811
    if before:
        _buy(door, monkeypatch, capsys, REQUEST, SECOND, KEPT)
        door.now[0] += LATER
    door.quotes, door.txids, door.paid = 1, [TXID], [answer(200, KEPT)]
    asks = len(door.requests)
    run = Running(door, monkeypatch)
    try:
        code, out, said = _retry(monkeypatch, capsys, entry, *REQUEST)
    finally:
        run.goes_on() if ends == "goes on" else run.dies()
    assert code == 1 and "payment" not in out and len(door.requests) == asks
    assert "another run of this helper" in said.lower() and "Let that run finish." in said
    assert "no record of this request" not in said
    if ends == "dies" and not before:
        code, _, said = _retry(monkeypatch, capsys, entry, *REQUEST)
        assert code == 1 and "no record of this request" in said
        return
    # The run's own answer once it has one; the earlier purchase's, with its time, if it died.
    txid = TXID if ends == "goes on" else SECOND
    _asks_about(door, monkeypatch, txid, KEPT)
    code, out, said = _retry(monkeypatch, capsys, entry, *REQUEST)
    assert code == 0 and out["payment"]["txid"] == txid
    if ends == "dies":
        _dated(out, said)


@ENTRIES
def test_another_request_s_run_stands_in_no_one_s_way(door, monkeypatch, capsys, entry):  # noqa: F811
    _buy(door, monkeypatch, capsys, ["POST", REQUEST[1], '{"input": "other"}'], SECOND, KEPT)
    door.quotes = 1
    run = Running(door, monkeypatch)
    try:
        _asks_about(door, monkeypatch, SECOND, KEPT)
        code, out, _ = _retry(monkeypatch, capsys, entry, "POST", REQUEST[1], '{"input": "other"}')
    finally:
        run.dies()
    assert code == 0 and out["payment"]["txid"] == SECOND
