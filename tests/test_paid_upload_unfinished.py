"""A paid /upload whose file did not arrive leads back to its payment.

Whatever stops the file's sending after the paid answer, the ending names the
payment, its record and the one command that sends the file again to the place
that payment bought (`retry-upload`), on stdout and in the message; a plain
`upload` of the same file goes to that same place; and neither makes a payment.
When that place has expired, or the answer named none, the ending says so and
that a new `upload` is a new purchase.

The same faked door as tests/test_payment_status.py.  No socket is reached.
"""
from __future__ import annotations

import json
import time

import pytest
import requests

import test_payment_status
from conftest import FakeResponse
from lib import payment, upload
from test_every_ending import _documents, _main
from test_payment_status import (RECEIPT, SERVER, TXID, _closed, _open, answer,
                                 door)  # noqa: F401  (the fixture)

LIVES = 604_000
STORAGE = "https://storage.example.test/bucket/cdn/id1"
KNOWN_HEADERS = {"x-amz-meta-custom-time": "2027-01-01T00:00:00.000Z", "content-length": "5"}


def _slot_url(at: float, lives=LIVES, prefix="X-Amz") -> str:
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(at))
    return f"{STORAGE}?{prefix}-Date={stamp}&{prefix}-Expires={lives}&{prefix}-Signature=5ec7e7"


def _paid(url=None, **more):
    return answer(200, {"status": "success", "uploadURL": url or _slot_url(1000),
                        "requiredHeaders": KNOWN_HEADERS, "amount": 5, **more})


class Storage:
    """The storage the file is PUT to: each outcome an exception or a status."""

    def __init__(self, monkeypatch):
        self.outcomes, self.puts = [], []
        monkeypatch.setattr(requests, "put", self._put)

    def _put(self, url, data=None, headers=None, timeout=None):
        self.puts.append((url, data, headers))
        outcome = self.outcomes.pop(0) if self.outcomes else 200
        if isinstance(outcome, BaseException):
            raise outcome
        return FakeResponse(outcome, {"said": "storage"})


@pytest.fixture
def storage(door, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(test_payment_status, "URL", SERVER + "/upload")
    store = Storage(monkeypatch)
    store.file = tmp_path / "report one.txt"
    store.file.write_bytes(b"hello")
    store.argv = ["upload", str(store.file), SERVER, "60"]
    return store


def _run(monkeypatch, capsys, entry, *argv):
    """(exit code, every stdout document merged, all that was said)."""
    capsys.readouterr()
    code = _main(monkeypatch, entry, *argv)
    seen = capsys.readouterr()
    merged = {}
    for doc in _documents(seen.out):
        merged.update(doc)
    return code, merged, seen.out + seen.err


def _closed_path():
    return payment.PENDING_DIR.parent / "closed" / f"{TXID}.json"


STOPS = {
    "the connection drops": requests.ConnectionError("dropped at " + _slot_url(1000)),
    "the send times out": requests.Timeout("read timed out"),
    "the run is interrupted": KeyboardInterrupt(),
    "a header it cannot send": requests.exceptions.InvalidHeader("bad"),
    "storage answers 500": 500,
    "storage answers 403": 403,
}
ENTRIES = pytest.mark.parametrize("entry", ["helpers", "cli"])


@ENTRIES
@pytest.mark.parametrize("stop", STOPS)
def test_a_stopped_send_names_the_payment_the_record_and_the_one_command(
        door, storage, monkeypatch, capsys, entry, stop):  # noqa: F811
    door.paid.append(_paid())
    storage.outcomes.append(STOPS[stop])
    code, out, said = _run(monkeypatch, capsys, entry, *storage.argv)
    path = str(_closed_path())
    command = str(payment._recovery_command(_closed_path(), "retry-upload"))
    assert code == 1
    assert f"payment {TXID}" in said and path in said and command in said
    assert out["upload"] == {"record": path, "command": command}
    assert said.count(command + ".") == 0           # copied whole, the command runs
    assert "never makes a new payment" in said and "--pay-again" in said
    assert "5ec7e7" not in said                     # the place's signature is not printed
    # The one command: the same place, the same bytes and headers, and no payment.
    code, out, said = _run(monkeypatch, capsys, entry, "retry-upload", path)
    assert code == 0 and out["status"] == "success" and out["objectKey"] == "cdn/id1"
    first, second = storage.puts
    assert first == second and second[0] == _slot_url(1000) and second[1] == b"hello"
    assert len(door.actions) == 1 and len(door.asked(SERVER + "/upload")) == 2


@ENTRIES
def test_a_plain_upload_run_again_sends_to_the_same_place_and_pays_nothing(
        door, storage, monkeypatch, capsys, entry):  # noqa: F811
    door.paid.append(_paid())
    storage.outcomes.extend([requests.ConnectionError("dropped"), 500])
    assert _run(monkeypatch, capsys, entry, *storage.argv)[0] == 1
    assert _run(monkeypatch, capsys, entry, *storage.argv)[0] == 1
    code, out, said = _run(monkeypatch, capsys, entry, *storage.argv)
    assert code == 0 and out["status"] == "success"
    assert "makes no payment" in said
    assert len({put[0] for put in storage.puts}) == 1 and len(storage.puts) == 3
    assert len(door.actions) == 1 and len(door.asked(SERVER + "/upload")) == 2


def test_pay_again_buys_another_place(door, storage, monkeypatch, capsys):  # noqa: F811
    door.paid.append(_paid())
    storage.outcomes.append(500)
    assert _run(monkeypatch, capsys, "cli", *storage.argv)[0] == 1
    door.quotes, door.txids = 1, ["34" * 32]
    door.paid.append(_paid(_slot_url(1000).replace("id1", "id2")))
    code, out, _ = _run(monkeypatch, capsys, "cli", *storage.argv, "--pay-again")
    assert code == 0 and out["objectKey"] == "cdn/id2" and len(door.actions) == 2


@ENTRIES
@pytest.mark.parametrize("prefix", ["X-Amz", "X-Goog"])
def test_an_expired_place_is_said_and_a_new_upload_is_a_new_purchase(
        door, storage, monkeypatch, capsys, entry, prefix):  # noqa: F811
    door.paid.append(_paid(_slot_url(1000, prefix=prefix)))
    storage.outcomes.append(requests.ConnectionError("dropped"))
    assert _run(monkeypatch, capsys, entry, *storage.argv)[0] == 1
    door.now[0] = 1000 + LIVES
    code, out, said = _run(monkeypatch, capsys, entry, "retry-upload", str(_closed_path()))
    assert code == 1 and len(storage.puts) == 1 and len(door.actions) == 1
    assert "expired at 1970-01-08" in said and "a new `upload` is a new purchase" in said
    assert out["upload"] == {"record": str(_closed_path()), "command": None}
    # The next plain upload buys, and says first what the earlier payment came to.
    door.quotes, door.txids = 1, ["34" * 32]
    door.paid.append(_paid(_slot_url(door.now[0])))
    code, _, said = _run(monkeypatch, capsys, entry, *storage.argv)
    assert code == 0 and len(door.actions) == 2
    assert said.index("expired at 1970-01-08") < said.index("Paying ") and TXID in said


NO_PLACE = {
    "no uploadURL": answer(200, {"status": "success"}),
    "an uploadURL that is no text": answer(200, {"uploadURL": ["x"]}),
    "an uploadURL that is no web address": answer(200, {"uploadURL": "file:///etc/hosts"}),
    "a body that is no object": answer(200, ["ok"]),
}


@ENTRIES
@pytest.mark.parametrize("body", NO_PLACE)
def test_a_paid_answer_naming_no_place_says_the_payment_and_who_to_ask(
        door, storage, monkeypatch, capsys, entry, body):  # noqa: F811
    door.paid.append(NO_PLACE[body])
    code, out, said = _run(monkeypatch, capsys, entry, *storage.argv)
    path = str(_closed_path())
    assert code == 1 and storage.puts == [] and f"payment {TXID}" in said and path in said
    assert "named no place to put the file" in said and "operator" in said
    assert "a new `upload` is a new purchase" in said
    assert out["upload"] == {"record": path, "command": None}


def test_the_place_is_on_disk_before_the_file_is_sent_and_gone_once_it_is_stored(
        door, storage, monkeypatch, capsys):  # noqa: F811
    door.paid.append(_paid())
    seen = []

    def put(url, **kwargs):
        seen.append(json.loads(_closed_path().read_text()))
        return FakeResponse(200)
    monkeypatch.setattr(requests, "put", put)
    assert _run(monkeypatch, capsys, "cli", *storage.argv)[0] == 0
    kept = seen[0]["upload"]
    assert kept["uploadURL"] == _slot_url(1000) and kept["requiredHeaders"] == KNOWN_HEADERS
    assert kept["expires_at"] == 1000 + LIVES and kept["file"] == str(storage.file)
    (record,) = _closed(None)
    assert set(record["upload"]) == {"stored_at"}
    assert "identity_key" not in record and "request_sha256" not in record
    assert "5ec7e7" not in _closed_path().read_text()
    # Stored: nothing is sent again, and the same upload is a new purchase, as before.
    code, _, said = _run(monkeypatch, capsys, "cli", "retry-upload", str(_closed_path()))
    assert code == 1 and "already stored" in said and len(door.actions) == 1


@ENTRIES
def test_retry_upload_refuses_a_changed_or_missing_file_and_keeps_the_place(
        door, storage, monkeypatch, capsys, entry):  # noqa: F811
    door.paid.append(_paid())
    storage.outcomes.append(500)
    assert _run(monkeypatch, capsys, entry, *storage.argv)[0] == 1
    storage.file.write_bytes(b"other")
    code, out, said = _run(monkeypatch, capsys, entry, "retry-upload", str(_closed_path()))
    assert code == 1 and "not the file" in said and out["upload"]["command"]
    storage.file.unlink()
    code, _, said = _run(monkeypatch, capsys, entry, "retry-upload", str(_closed_path()))
    assert code == 1 and "Could not read" in said and len(storage.puts) == 1
    storage.file.write_bytes(b"hello")
    assert _run(monkeypatch, capsys, entry, "retry-upload", str(_closed_path()))[0] == 0


@pytest.mark.parametrize("held", ["{}", "[]", "nonsense", None, '{"state": "delivered"}'])
def test_retry_upload_on_a_record_of_no_paid_upload_stops_with_words(
        door, storage, monkeypatch, capsys, tmp_path, held):  # noqa: F811
    path = tmp_path / "r.json"
    if held is not None:
        path.write_text(held)
    code, out, said = _run(monkeypatch, capsys, "helpers", "retry-upload", str(path))
    assert code == 1 and out["error"] == "UploadError" and storage.puts == []


@ENTRIES
def test_retry_payment_that_settles_an_upload_names_the_command_that_sends_its_file(
        door, storage, monkeypatch, capsys, entry):  # noqa: F811
    door.manifest = None
    door.paid.append(answer(409, {"code": "ERR_PAYMENT_REPLAYED"}))
    assert _run(monkeypatch, capsys, entry, *storage.argv)[0] == 1
    door.paid.append(_paid())
    pending = str(payment.PENDING_DIR / f"{TXID}.json")
    code, out, said = _run(monkeypatch, capsys, entry, "retry-payment", pending)
    command = str(payment._recovery_command(_closed_path(), "retry-upload"))
    assert code == 0 and command in out["payment"]["message"]
    assert _run(monkeypatch, capsys, entry, "retry-upload", str(_closed_path()))[0] == 0
    assert len(door.actions) == 1 and storage.puts[0][0] == _slot_url(1000)


def test_a_refund_waiting_beside_the_answer_keeps_both_next_steps(
        door, storage, monkeypatch, capsys):  # noqa: F811
    from test_payment_status_fold import _refusing_wallet
    _refusing_wallet(monkeypatch)
    door.paid.append(_paid(refund=RECEIPT))
    storage.outcomes.append(500)
    code, _, said = _run(monkeypatch, capsys, "helpers", *storage.argv)
    (record,) = _open(None)
    pending = payment.PENDING_DIR / f"{TXID}.json"
    assert code == 1 and "import-refund" in said and "retry-upload" in said
    assert record["upload"]["uploadURL"] == _slot_url(1000)
    assert _run(monkeypatch, capsys, "helpers", "retry-upload", str(pending))[0] == 0
    (record,) = _open(None)                     # the refund still waits, with its identity
    assert "response" in record and record["identity_key"]


@pytest.mark.parametrize("url", [
    STORAGE, _slot_url(1000, lives="soon"), _slot_url(1000, lives=-5), _slot_url(1000, lives=10**30),
    STORAGE + "?X-Amz-Date=yesterday&X-Amz-Expires=5"])
def test_a_place_whose_life_cannot_be_read_is_tried_and_storage_decides(
        door, storage, monkeypatch, capsys, url):  # noqa: F811
    door.paid.append(_paid(url))
    storage.outcomes.append(requests.ConnectionError("dropped"))
    assert _run(monkeypatch, capsys, "cli", *storage.argv)[0] == 1
    assert _closed(None)[0]["upload"]["expires_at"] is None
    assert _run(monkeypatch, capsys, "cli", "retry-upload", str(_closed_path()))[0] == 0


def test_a_strange_manifest_after_the_file_is_stored_does_not_lose_the_result(
        door, storage, monkeypatch, capsys):  # noqa: F811
    door.paid.append(_paid())
    monkeypatch.setattr(upload, "_fetch_manifest", lambda server: ["not a manifest"])
    code, out, _ = _run(monkeypatch, capsys, "cli", *storage.argv)
    assert code == 0 and out["status"] == "success"


def test_a_record_that_cannot_be_read_after_the_payment_still_names_the_payment(
        door, storage, monkeypatch, capsys):  # noqa: F811
    door.paid.append(_paid())

    def put(url, **kwargs):
        _closed_path().unlink()
        raise requests.ConnectionError("dropped")
    monkeypatch.setattr(requests, "put", put)
    code, _, said = _run(monkeypatch, capsys, "helpers", *storage.argv)
    assert code == 1 and TXID in said and str(_closed_path()) in said
