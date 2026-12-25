"""An answer that could not be written out is said in two plain lines, and the exit code is
the helper's own, 1: that it was not written, then that the payment is recorded and the one
command that asks for its answer and pays nothing more.  A command that hands over no paid
answer says the first line only, and a stop says its own message.  What is on disk, and every lock, is as it was.

Each script runs as a process of its own whose stdout is a pipe nobody reads
(tests/one_real_run.py); the named command is then run here, on the same records.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from lib import channels, payment
from test_every_ending import _main
from test_paid_upload_unfinished import (ENTRIES, _closed_path, _paid, _run,
                                         storage)  # noqa: F401  (the fixture)
from test_payment_status import (MANIFEST, RECEIPT, SERVED, SERVER, TXID, URL, answer,
                                 door)  # noqa: F401  (the fixture)
from test_payment_status_fold import _refusing_wallet
from test_served_and_given import (ANSWERS, HOW, PAY, REPLAYED, TITLE, Stops, _next, _pending,
                                   _record, _stopped)

TESTS = Path(__file__).resolve().parent
SKILL = TESTS.parent / "skills" / "x402"
SCRIPTS = {"cli": SKILL / "cli.py", "helpers": SKILL / "scripts" / "brc31_helpers.py"}
NOT_WRITTEN = "The answer could not be written out: "
RECORDED = "The payment is recorded; this command asks for its answer and pays nothing more: "
STOP_UNREAD = "The message below could not be written to stdout: "


def _real_run(tmp_path, entry, *argv, paid=(), status=(), refuses=False, upload=False,
              stored=(), gone=("stdout",)):
    """(exit code, stderr, payments made) of the script's own process, the readers of
    ``gone`` having left; a stdout still read goes to the file ``stdout``."""
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"folder": str(tmp_path), "paid": paid, "status": status,
                                "refuses": refuses, "upload": upload, "storage": stored}))
    reader, writer = os.pipe()
    os.close(reader)
    try:
        with open(tmp_path / "stdout", "wb") as read:
            ran = subprocess.run(
                [sys.executable, str(TESTS / "one_real_run.py"), str(SCRIPTS[entry]), str(plan), *argv],
                stdout=writer if "stdout" in gone else read,
                stderr=writer if "stderr" in gone else subprocess.PIPE, timeout=60,
                env={**os.environ, "HOME": str(tmp_path), "PYTHONPATH": os.pathsep.join(
                    dict.fromkeys([str(TESTS), str(SKILL), *filter(None, sys.path)])),  # each once
                     "PYTHONDONTWRITEBYTECODE": "1"})
    finally:
        os.close(writer)
    said = (ran.stderr or b"").decode()
    assert (tmp_path / "ran.json").is_file(), said
    counts = json.loads((tmp_path / "ran.json").read_text())
    assert counts["connects"] == 0
    return ran.returncode, said, counts["actions"]


def _named(said):
    """The command of the second line, after checking both lines are there, last, and all."""
    first, second = said.splitlines()[-2:]
    assert first.startswith(NOT_WRITTEN) and second.startswith(RECORDED), said
    assert said.count(NOT_WRITTEN) == said.count(RECORDED) == 1
    argv = shlex.split(second[len(RECORDED):])      # copied whole, it runs
    assert Path(argv[1]) == SCRIPTS["helpers"] and Path(argv[3]).is_file()
    return argv[2:]


@ENTRIES
@pytest.mark.parametrize("which", ANSWERS)
@pytest.mark.parametrize("refuses", [False, True], ids=["", "refund refused"])
def test_an_answer_nobody_reads_is_said_in_two_lines_and_the_command_gets_it(
        door, monkeypatch, capsys, tmp_path, entry, which, refuses):  # noqa: F811
    paid, status = ANSWERS[which]
    code, said, actions = _real_run(tmp_path, entry, *PAY, paid=paid, status=status,
                                    refuses=refuses)
    assert code == 1 and "Traceback" not in said and "Exception ignored" not in said, said
    named = _named(said)
    assert named == ["retry-payment", str(_pending())] and actions == 1
    assert _record()[0] == "open" and not list((tmp_path / "locks").iterdir())
    # The command, as it was named: the answer, and no payment.
    door.requests.append(("POST", URL, None))           # the first run asked the price
    door.paid[:], door.status[:] = [REPLAYED] * 2, [answer(200, SERVED)]
    code, _, said = _run(monkeypatch, capsys, "helpers", *named)
    assert code == 0 and TITLE in said and door.actions == []
    assert _record()[0] == "closed"


@ENTRIES
def test_a_saved_answer_nobody_reads_again_is_said_the_same_way(tmp_path, door, entry):  # noqa: F811
    paid, status = ANSWERS["with a part back"]
    _real_run(tmp_path, entry, *PAY, paid=paid, status=status, refuses=True)
    code, said, actions = _real_run(tmp_path, entry, *_next("retry-payment"))
    assert code == 1 and "Traceback" not in said and actions == 0
    assert _named(said) == ["retry-payment", str(_pending())]


@ENTRIES
@pytest.mark.parametrize("command", ["upload", "retry-upload"])
def test_an_upload_s_result_nobody_reads_names_the_command_that_gives_it(
        door, storage, monkeypatch, capsys, tmp_path, entry, command):  # noqa: F811
    code, said, actions = _real_run(tmp_path, entry, *storage.argv, paid=[_paid()], upload=True)
    if command == "retry-upload":
        assert code == 1
        code, said, actions = _real_run(tmp_path, entry, *_named(said), upload=True)
        assert actions == 0
    assert code == 1 and "Traceback" not in said
    assert _named(said) == ["retry-upload", str(_closed_path())]
    code, out, _ = _run(monkeypatch, capsys, "helpers", *_named(said))
    assert code == 0 and out["objectKey"] and storage.puts == [] and door.actions == []


@ENTRIES
def test_retry_payment_of_an_upload_nobody_reads_names_the_command_that_sends_the_file(
        door, storage, monkeypatch, capsys, entry):  # noqa: F811
    lost = [answer(502, None, signed=False)] * 30
    door.paid.extend(lost)
    door.status.extend(lost)
    assert _run(monkeypatch, capsys, entry, *storage.argv)[0] == 1
    door.paid[:] = [_paid()]
    door.status[:] = [answer(200, dict(SERVED, answer={"status": 200, "body": _paid()[1]}))]
    capsys.readouterr()
    code = _stopped_in_place(monkeypatch, entry, "retry-payment", str(_pending()))
    said = capsys.readouterr().err
    assert code == 1 and _named(said) == ["retry-upload", str(_closed_path())]


def _stopped_in_place(monkeypatch, entry, *argv):
    with monkeypatch.context() as broken:
        broken.setattr(sys, "stdout", _Full())
        return _main(broken, entry, *argv)


class _Full(Stops):
    """A stdout that takes nothing; it keeps the record as it is at the first write."""

    def __init__(self):
        super().__init__(HOW["the write fails"])


@ENTRIES
@pytest.mark.parametrize("how", ["the write fails", "the reader is gone"])
@pytest.mark.parametrize("which", ANSWERS)
@pytest.mark.parametrize("refuses", [False, True], ids=["", "refund refused"])
def test_nothing_on_disk_changes_once_the_write_has_failed(
        door, monkeypatch, capsys, entry, how, which, refuses):  # noqa: F811
    paid, status = ANSWERS[which]
    door.paid.extend(paid)
    door.status.extend(status)
    if refuses:
        _refusing_wallet(monkeypatch)
    disk, closed = _stopped(door, monkeypatch, entry, how, *PAY)
    assert _pending().read_text() == disk and not closed and not _closed_path().is_file()
    assert not list((payment.PENDING_DIR.parent / "locks").iterdir())
    assert _named(capsys.readouterr().err) == ["retry-payment", str(_pending())]


@ENTRIES
def test_with_nobody_to_read_stderr_either_nothing_is_said_and_the_exit_is_1(
        tmp_path, door, entry):  # noqa: F811
    code, _, _ = _real_run(tmp_path, entry, *PAY, paid=ANSWERS["the paid answer"][0],
                           gone=("stdout", "stderr"))
    assert code == 1
    assert not _closed_path().is_file()


UNPAID = {"list": ["list"], "auth": ["auth", "GET", URL], "discover": ["discover", MANIFEST],
          "identity": ["identity"]}


@pytest.mark.parametrize("entry, command", [
    (entry, command) for entry in SCRIPTS for command in UNPAID
    if (entry, command) != ("cli", "discover")])
def test_a_command_with_no_paid_answer_names_no_payment(tmp_path, entry, command):
    code, said, actions = _real_run(tmp_path, entry, *UNPAID[command])
    assert code == 1 and "Traceback" not in said and "Exception ignored" not in said, said
    assert said.splitlines()[-1].startswith(NOT_WRITTEN) and RECORDED not in said
    assert actions == 0


# Stops whose record keeps a refund link, which they write on stdout: no answer known; an
# answer saved, its refund refused, and what is owed beside it unread.
NO_ANSWER = {
    "owed": [answer(503, {"txid": TXID, "state": "owed", "owed_url": "/owed/x"}),
             *[answer(502, None, signed=False)] * 30],
    "served, not handed over": [answer(200, dict(SERVED, refund=RECEIPT, claim_id="c1",
                                                 refund_owed="no link"))],
}


@ENTRIES
@pytest.mark.parametrize("stop", NO_ANSWER)
def test_a_stop_nobody_reads_names_no_answer(tmp_path, door, entry, stop):  # noqa: F811
    code, said, _ = _real_run(tmp_path, entry, *PAY, paid=[REPLAYED], status=NO_ANSWER[stop],
                              refuses=True)
    assert code == 1 and "Traceback" not in said
    assert (STOP_UNREAD in said) == (entry == "helpers") and NOT_WRITTEN not in said
    assert RECORDED not in said and _record()[0] == "open"


# --- a stop's own message --------------------------------------------------------------------

LOST = [answer(502, None, signed=False)] * 30
STOPS = {"pay": dict(paid=LOST, status=LOST),
         "upload": dict(paid=[_paid()], upload=True, stored=[403])}


def _disk(folder):
    """Every record, session, refund and lock: its path and its bytes."""
    return {str(path.relative_to(folder)): path.read_bytes()
            for name in ("pending", "closed", "sessions", "refunds", "locks")
            for path in (folder / name).rglob("*") if path.is_file()}


@ENTRIES
@pytest.mark.parametrize("command", STOPS)
def test_a_stop_nobody_reads_on_stdout_says_its_own_message_on_stderr(
        door, storage, tmp_path, entry, command):  # noqa: F811
    argv = PAY if command == "pay" else storage.argv
    code, said, actions = _real_run(tmp_path, entry, *argv, **STOPS[command], gone=())
    assert code == 1 and actions == 1
    disk = _disk(tmp_path)
    if entry == "helpers":
        message = json.loads((tmp_path / "stdout").read_text())["message"]
    else:
        message = next(line for line in said.splitlines() if line.startswith("Error: "))
    record = _pending() if command == "pay" else _closed_path()
    again = "retry-payment" if command == "pay" else "retry-upload"
    assert str(record) in message and str(payment._recovery_command(record, again)) in message
    for name in ("pending", "closed", "sessions", "refunds", "locks"):
        shutil.rmtree(tmp_path / name, ignore_errors=True)
    # The same run, its stdout read by nobody.
    code, said, actions = _real_run(tmp_path, entry, *argv, **STOPS[command])
    assert code == 1 and actions == 1 and "Traceback" not in said, said
    assert message in said.splitlines() and RECORDED not in said
    if entry == "helpers":
        first, second = said.splitlines()[-2:]
        assert first.startswith(STOP_UNREAD) and second == message
        assert NOT_WRITTEN not in said
    assert disk and _disk(tmp_path) == disk


# --- only a failed write is called one ------------------------------------------------------

class _NoText:
    def __str__(self):
        raise ValueError("no text")


@pytest.mark.parametrize("value, error", [({"a": object()}, TypeError), (_NoText(), ValueError)],
                         ids=["no JSON", "no text"])
def test_what_cannot_be_made_into_text_raises_its_own_error(value, error, capsys):
    with pytest.raises(error):
        channels.data(value)
    assert capsys.readouterr().out == ""


def test_an_error_that_is_not_a_failed_write_passes_through_the_end(capsys):
    def command():
        raise LookupError("another error")
    with pytest.raises(LookupError, match="another error"):
        channels.ended(command)
    assert capsys.readouterr() == ("", "")


# --- a closed record keeps no answer --------------------------------------------------------

@ENTRIES
def test_a_closed_record_holds_neither_the_saved_answer_nor_its_mark(
        door, monkeypatch, capsys, entry):  # noqa: F811
    paid, _ = ANSWERS["with a part back"]
    door.paid.extend(paid)
    with monkeypatch.context() as refusing:
        _refusing_wallet(refusing)
        _stopped(door, refusing, entry, "the run is stopped", *PAY)
    assert {"response", "ungiven"} <= set(_record()[1])
    assert _run(monkeypatch, capsys, entry, *_next("pay"))[0] == 0
    where, record = _record()
    assert where == "closed" and not {"response", "ungiven", "payment", "body"} & set(record)
    assert TITLE not in _closed_path().read_text()
    assert record["refunds"] == [{"txid": RECEIPT["txid"], "satoshis": 3, "in_answer": True}]
