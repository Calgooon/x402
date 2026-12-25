"""Two rules about a record that holds a refund the wallet did not take, each through both
entry points.

AN ANSWER SAVED ON DISK AND NOT YET GIVEN IS GIVEN FROM THE DISK: the next `pay` of that
request, and `retry-payment` on that record, hand over the saved answer, offer its refund to
the wallet once more, and ask no door and make no payment.  It counts as given once written.

A REFUND SAVED ON DISK AND NOT YET TAKEN IS NEVER DROPPED: whatever a door's route would
answer and whichever command runs, its `import-refund` command still imports it, once.

The same faked door as tests/test_payment_status.py.  No socket is reached.
"""
from __future__ import annotations

import base64
import json
import re
import sys

import pytest

from lib import payment, payment_status
from test_every_ending import _documents, _main
from test_paid_upload_unfinished import ENTRIES, _closed_path, _run
from test_payment_status import (DELIVERED_JOB, JOB, KEPT, NOT_KNOWN, POLL, RECEIPT, SERVED,
                                 SERVER, TXID, answer, door)  # noqa: F401  (the fixture)
from test_payment_status_fold import OWED, UNCONFIRMED, UNKEPT, UNSETTLED, _refusing_wallet
from test_served_and_given import BESIDE, PAY, REPLAYED, _next, _pending, _record, _stopped

COMMANDS = pytest.mark.parametrize("command", ["pay", "retry-payment"])
PART = dict(KEPT, excessRefund=RECEIPT)
# How a served answer comes with a refund: (the paid answers, the route's, the poll link's),
# and the answer's body as it is handed over.
SAVED = {
    "in the answer": (([answer(200, PART)], [], []), PART),
    "in the kept copy": (([REPLAYED], [answer(200, dict(SERVED, answer={
        "status": 200, "body": PART}))], []), PART),
    "beside the kept copy": (([REPLAYED], [answer(200, dict(SERVED, refund=RECEIPT))], []), KEPT),
    "beside a job": (([REPLAYED], [answer(200, dict(JOB, refund=RECEIPT))], []),
                     {"state": "job", "job_id": "job1", "poll_url": POLL}),
    "not served": (([answer(500, {"code": "ERR_UPSTREAM", "refund": RECEIPT})], [], []), None),
    "beside a job's answer": (([REPLAYED], [answer(200, dict(DELIVERED_JOB, refund=RECEIPT))],
                               [answer(200, {"result": "video"})]), {"result": "video"}),
}
# Every answer the route can give about a payment.
ROUTE = {
    "served, kept": answer(200, SERVED),
    "served_unkept": answer(200, UNKEPT),
    "served_unkept, another refund beside it": answer(200, dict(UNKEPT, refund=BESIDE)),
    "served by a job": answer(200, DELIVERED_JOB),
    "job": answer(200, JOB),
    "refunded": answer(200, {"txid": TXID, "state": "refunded", "refund": BESIDE}),
    "refunded, no receipt": answer(200, {"txid": TXID, "state": "refunded",
                                         "receipt_kept": False}),
    "owed": answer(503, {"txid": TXID, "state": "owed", "owed_url": "/owed/x"}),
    "not_credited": answer(200, {"txid": TXID, "state": "not_credited"}),
    "not_known": answer(404, NOT_KNOWN),
    "unconfirmed": answer(200, UNCONFIRMED),
    "unavailable": answer(503, {"txid": TXID, "state": "unavailable"}),
    "no answer": answer(502, None, signed=False),
}


def _save(door, monkeypatch, capsys, entry, which="in the answer", given=False):  # noqa: F811
    """A run whose wallet refused the refund: its answer written, or the run stopped first."""
    door.paid[:], door.status[:], door.polls[:] = ([*x] for x in SAVED[which][0])
    with monkeypatch.context() as refusing:
        _refusing_wallet(refusing)
        if given:
            assert _run(refusing, capsys, entry, *PAY)[0] == (which == "not served")
        else:
            _stopped(door, refusing, entry, "the run is stopped", *PAY)
    where, record = _record()
    assert where == "open" and "response" in record and bool(record.get("ungiven")) != given


class Copies:
    """A stdout that keeps what is written, and the record on disk at the last write."""
    encoding = "utf-8"

    def __init__(self):
        self.text, self.disk = "", None

    def write(self, text):
        self.text += text
        self.disk = _pending().read_text()

    def flush(self):
        pass


def _shown(text):
    """The documents on stdout, without the times of the wallet's answers."""
    return _documents(re.sub(r"\(at [^)]*\)", "(at a time)", text))


def _less_its_time(text):
    """What a later giving printed, without when its payment was made (1000, by the door's
    clock), which it must hold: the two fields, and the words first in the message."""
    ago = re.search('"paid_ago": "([^"]*)"', text).group(1)
    for each in (f',\n    "paid_at": "1970-01-01T00:16:40Z",\n    "paid_ago": "{ago}"',
                 f"This is the answer to the payment made at 1970-01-01T00:16:40Z, {ago} ago. "):
        assert text.count(each) == 1, text
        text = text.replace(each, "")
    return text


def _asked(door):  # noqa: F811
    return len(door.requests), door.manifest_reads, len(door.actions)


def _imports_once(door, monkeypatch, capsys, path):  # noqa: F811
    """The saved refund is still there: its command imports it, and it is that refund."""
    before = len(door.imports)
    code, _, said = _run(monkeypatch, capsys, "helpers", "import-refund", str(path))
    assert code == 0, said
    assert len(door.imports) == before + 1
    assert (door.imports[-1]["outputs"][0]["paymentRemittance"]["derivationPrefix"]
            == RECEIPT["derivationPrefix"])
    assert bytes(door.imports[-1]["tx"]) == base64.b64decode(RECEIPT["transaction"])


SERVED_WITH = [which for which in SAVED if which != "not served"]
GIVEN = pytest.mark.parametrize("which, given", [
    ("in the answer", False), ("beside the kept copy", False), ("in the answer", True),
    ("beside the kept copy", True), ("not served", True)], ids=[
    "in it, not given", "beside it, not given", "in it, given", "beside it, given", "not served"])


# --- a saved answer is given from the disk -------------------------------------------------

@ENTRIES
@COMMANDS
@pytest.mark.parametrize("which", SERVED_WITH)
@pytest.mark.parametrize("route", [True, False], ids=["route", "no route"])
@pytest.mark.parametrize("late", [0, 3600])
def test_a_saved_answer_is_given_from_the_disk_and_nobody_is_asked(
        door, monkeypatch, capsys, entry, command, which, route, late):  # noqa: F811
    door.paid[:], door.status[:], door.polls[:] = ([*x] for x in SAVED[which][0])
    first = Copies()
    with monkeypatch.context() as refusing:
        _refusing_wallet(refusing)
        refusing.setattr(sys, "stdout", first)
        assert _main(refusing, entry, *PAY) == 0
    _pending().write_text(first.disk)               # the run ended before it said so on disk
    assert "ungiven" in json.loads(first.disk)
    if not route:
        door.manifest = None
    door.now[0] += late
    door.quotes = 1                                 # a price would be given if asked
    asked = _asked(door)
    # The wallet still refuses: what the first run wrote, with the refund's command.
    with monkeypatch.context() as refusing:
        _refusing_wallet(refusing)
        capsys.readouterr()
        assert _main(refusing, entry, *_next(command)) == 0
    text = _less_its_time(capsys.readouterr().out)
    assert _asked(door) == asked and _shown(text) == _shown(first.text)
    body = _documents(text)[0]
    assert (json.loads(body["body"]) if entry == "helpers" else body) == SAVED[which][1]
    out = {key: value for shown in _documents(text) for key, value in shown.items()}
    assert out["payment"]["message"].startswith("The request was served; ")
    assert out["refund"]["accepted"] is False and "import-refund" in out["refund"]["command"]
    where, record = _record()
    assert where == "open" and "response" in record and "ungiven" not in record
    _imports_once(door, monkeypatch, capsys, _pending())


@ENTRIES
@COMMANDS
@pytest.mark.parametrize("which", SERVED_WITH)
def test_a_saved_answer_s_refund_is_offered_again_and_closes_the_record_once_taken(
        door, monkeypatch, capsys, entry, command, which):  # noqa: F811
    _save(door, monkeypatch, capsys, entry, which)
    asked = _asked(door)
    code, out, _ = _run(monkeypatch, capsys, entry, *_next(command))
    assert code == 0 and _asked(door) == asked and len(door.imports) == 1
    assert out["refund"]["accepted"] is True and out["payment"]["state"] == "delivered"
    assert "3 of the 5 sats paid came back" in out["payment"]["message"]
    assert _record()[0] == "closed"


@ENTRIES
@COMMANDS
@pytest.mark.parametrize("wallet", ["takes it", "refuses it"])
def test_a_saved_answer_not_written_again_is_still_not_given(
        door, monkeypatch, capsys, entry, command, wallet):  # noqa: F811
    _save(door, monkeypatch, capsys, entry)
    asked = _asked(door)
    with monkeypatch.context() as context:
        if wallet == "refuses it":
            _refusing_wallet(context)
        for how in ("the write fails", "the run is stopped"):
            disk, closed = _stopped(door, context, entry, how, *_next(command))
            assert not closed and json.loads(disk)["ungiven"]
            assert _record()[1]["ungiven"]
    code, out, _ = _run(monkeypatch, capsys, entry, *_next(command))
    assert code == 0 and _asked(door) == asked and len(door.imports) == 1
    assert "3 of the 5 sats paid came back" in out["payment"]["message"]
    assert _record()[0] == "closed"


@ENTRIES
@COMMANDS
def test_a_refund_beside_the_saved_answer_and_one_in_it_are_each_kept_or_taken(
        door, monkeypatch, capsys, entry, command):  # noqa: F811
    """The one beside it first: the answer's own never takes its place while it waits."""
    SAVED_TWO = answer(200, dict(SERVED, refund=RECEIPT, answer={
        "status": 200, "body": dict(KEPT, refund=BESIDE)}))
    monkeypatch.setitem(SAVED, "two", (([REPLAYED], [SAVED_TWO], []), None))
    _save(door, monkeypatch, capsys, entry, "two")
    with monkeypatch.context() as refusing:
        _refusing_wallet(refusing)
        _stopped(door, refusing, entry, "the run is stopped", *_next(command))
    held = payment._waiting_refund(_record()[1])
    assert held.txid == RECEIPT["txid"]
    code, out, _ = _run(monkeypatch, capsys, entry, *_next(command))
    assert code == 0 and len(door.imports) == 2 and _record()[0] == "closed"
    assert "4 of the 5 sats paid came back" in out["payment"]["message"]


@ENTRIES
def test_a_refund_imported_by_hand_leaves_the_saved_answer_to_be_given(
        door, monkeypatch, capsys, entry):  # noqa: F811
    _save(door, monkeypatch, capsys, entry, "beside the kept copy")
    _imports_once(door, monkeypatch, capsys, _pending())
    asked = _asked(door)
    code, out, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 0 and KEPT["result"]["title"] in said and _asked(door) == asked
    assert len(door.imports) == 1 and _record()[0] == "closed"


@ENTRIES
@COMMANDS
def test_one_refund_imported_by_hand_says_nothing_of_the_other(
        door, monkeypatch, capsys, entry, command):  # noqa: F811
    """The answer's own refund, refused after that import, waits with its own command."""
    door.paid.append(REPLAYED)
    door.status.append(answer(200, dict(SERVED, refund=BESIDE, answer={
        "status": 200, "body": PART})))
    with monkeypatch.context() as refusing:
        _refusing_wallet(refusing)
        _stopped(door, refusing, entry, "the run is stopped", *PAY)
    assert _run(monkeypatch, capsys, "helpers", "import-refund", str(_pending()))[0] == 0
    with monkeypatch.context() as refusing:
        _refusing_wallet(refusing)
        assert _run(refusing, capsys, entry, *_next(command))[0] == 0
    assert payment._waiting_refund(_record()[1]).txid == RECEIPT["txid"]
    _imports_once(door, monkeypatch, capsys, _pending())


@ENTRIES
def test_a_link_still_owed_beside_a_saved_answer_is_said_with_it(
        door, monkeypatch, capsys, entry):  # noqa: F811
    """The run ended while that link was being asked."""
    door.paid.append(REPLAYED)
    door.status.append(answer(200, dict(SERVED, refund=RECEIPT, refund_owed=OWED)))

    def interrupted(record, link):
        raise KeyboardInterrupt
    with monkeypatch.context() as refusing:
        _refusing_wallet(refusing)
        refusing.setattr(payment_status, "_redeem_owed", interrupted)
        assert _run(refusing, capsys, entry, *PAY)[0] != 0
    code, out, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 0 and KEPT["result"]["title"] in said and len(door.actions) == 1
    assert out["refund_links"]["owed_url"] == SERVER + OWED["owed_url"]


def test_a_program_that_calls_the_library_is_given_the_saved_answer_once(
        door, monkeypatch, capsys):  # noqa: F811
    _save(door, monkeypatch, capsys, "cli")
    _refusing_wallet(monkeypatch)
    result = payment.retry_payment(_pending())
    assert json.loads(result.text) == PART and "ungiven" not in _record()[1]
    with pytest.raises(payment.PaymentError, match="import-refund"):
        payment.retry_payment(_pending())


# --- a saved refund is never dropped -------------------------------------------------------

@ENTRIES
@COMMANDS
@GIVEN
@pytest.mark.parametrize("late", [0, 3600])
@pytest.mark.parametrize("said", ROUTE)
def test_whatever_the_route_answers_a_saved_refund_is_still_imported_once(
        door, monkeypatch, capsys, entry, command, which, given, late, said):  # noqa: F811
    _save(door, monkeypatch, capsys, entry, which, given)
    door.now[0] += late
    door.quotes, door.txids = 1, ["34" * 32]
    door.paid[:] = [REPLAYED] * 9 if not given else [answer(200, {"ok": True})]
    door.status[:] = [ROUTE[said]] * 40
    door.owed[:], door.polls[:] = [UNSETTLED] * 9, [answer(404, {"code": "NOT_FOUND"})] * 9
    asked = len(door.asked())
    with monkeypatch.context() as refusing:
        _refusing_wallet(refusing)
        code, out, text = _run(refusing, capsys, entry, *_next(command))
    assert "import-refund" in text and len(door.asked()) == asked
    assert code == (1 if given and command == "retry-payment" else 0)
    assert len(door.actions) == (2 if given and command == "pay" else 1)
    assert "response" in json.loads(_pending().read_text())
    _imports_once(door, monkeypatch, capsys, _pending())


@ENTRIES
@COMMANDS
@pytest.mark.parametrize("late", [0, 3600])
@pytest.mark.parametrize("said", ROUTE)
def test_whatever_the_route_answers_a_refund_not_taken_is_offered_again_and_never_dropped(
        door, monkeypatch, capsys, entry, command, late, said):  # noqa: F811
    """The wallet takes refunds in again: that refund is in it, once, after the next command."""
    _save(door, monkeypatch, capsys, entry)
    door.now[0] += late
    door.paid[:], door.status[:] = [REPLAYED] * 9, [ROUTE[said]] * 40
    door.owed[:], door.polls[:] = [UNSETTLED] * 9, [answer(404, {"code": "NOT_FOUND"})] * 9
    _run(monkeypatch, capsys, entry, *_next(command))
    assert [sent["outputs"][0]["paymentRemittance"]["derivationPrefix"] for sent in door.imports
            if bytes(sent["tx"]) == base64.b64decode(RECEIPT["transaction"])] == ["rp"]
    assert len(door.imports) == 1 and len(door.actions) == 1 and _record()[0] == "closed"


@GIVEN
@pytest.mark.parametrize("said", ROUTE)
def test_the_route_is_not_asked_about_a_record_that_holds_a_saved_refund(
        door, monkeypatch, capsys, which, given, said):  # noqa: F811
    _save(door, monkeypatch, capsys, "cli", which, given)
    door.status[:] = [ROUTE[said]] * 40
    asked = len(door.asked())
    before = _pending().read_text()
    assert payment_status.settle(json.loads(before), _pending()) is None
    assert len(door.asked()) == asked and _pending().read_text() == before
    _imports_once(door, monkeypatch, capsys, _pending())


@ENTRIES
@GIVEN
def test_buying_again_on_purpose_says_the_refund_s_command_first_and_keeps_it(
        door, monkeypatch, capsys, entry, which, given):  # noqa: F811
    _save(door, monkeypatch, capsys, entry, which, given)
    for txid in ("34" * 32, "56" * 32):
        door.quotes, door.txids = 1, [txid]
        door.paid[:] = [answer(200, {"ok": True})]
        code, _, said = _run(monkeypatch, capsys, entry, *PAY, "--pay-again")
        assert code == 0
        if txid == "34" * 32:
            assert said.index("import-refund") < said.index("Paying ")
        payment.prune_closed(door.now[0] + 10 * payment.CLOSED_RETENTION_SECONDS)
    _imports_once(door, monkeypatch, capsys, _pending())


@ENTRIES
@COMMANDS
def test_a_stop_on_a_payment_served_with_no_copy_kept_names_the_refund_s_command(
        door, monkeypatch, capsys, entry, command):  # noqa: F811
    door.paid.append(REPLAYED)
    door.status.append(answer(200, dict(UNKEPT, refund=RECEIPT)))
    with monkeypatch.context() as refusing:
        _refusing_wallet(refusing)
        assert _run(refusing, capsys, entry, *PAY)[0] == 1
    asked = _asked(door)
    code, _, said = _run(monkeypatch, capsys, entry, *_next(command))
    assert code == 1 and _asked(door) == asked
    assert str(payment._recovery_command(_pending(), "import-refund")) in said
    _imports_once(door, monkeypatch, capsys, _pending())


# --- a stop gives no answer ----------------------------------------------------------------

@ENTRIES
@COMMANDS
def test_a_stop_gives_no_answer_so_the_next_command_still_does(
        door, monkeypatch, capsys, entry, command):  # noqa: F811
    door.paid.append(REPLAYED)
    door.status.append(answer(200, dict(SERVED, refund=RECEIPT, refund_owed="no link")))
    with monkeypatch.context() as refusing:
        _refusing_wallet(refusing)
        code, _, said = _run(refusing, capsys, entry, *PAY)
    assert code == 1 and KEPT["result"]["title"] not in said
    assert _record()[1]["ungiven"]
    asked = _asked(door)
    door.quotes = 1
    code, _, said = _run(monkeypatch, capsys, entry, *_next(command))
    assert code == 0 and KEPT["result"]["title"] in said and _asked(door) == asked
    assert len(door.imports) == 1 and not _pending().is_file() and _closed_path().is_file()
