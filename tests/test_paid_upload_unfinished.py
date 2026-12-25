"""A paid /upload whose file did not arrive leads back to its payment.

Whatever stops the file's sending after the paid answer, the ending names the
payment, its record and the one command that sends the file again to the place
that payment bought (`retry-upload`), on stdout and in the message; a plain
`upload` of the same file goes to that same place; and neither makes a payment.
When that place has expired, or the hosting paid for has ended, the ending says so
and that a new `upload` is a new purchase; when the answer named none, a plain
`upload` stops.  A stored file's result is kept until it has been given.

The same faked door as tests/test_payment_status.py.  No socket is reached.
"""
from __future__ import annotations

import json
import time

import pytest
import requests

import test_payment_status
from conftest import FakeResponse, FileResponse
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
        self.outcomes, self.puts, self.options = [], [], []
        monkeypatch.setattr(requests, "put", self._put)
        # What a GET of a public address or of the manifest answers: one outcome each,
        # by the start of its URL (else what the door's fixture answers).
        self.gets, self.asked = {}, []
        door_get = requests.get

        def get(url, **kwargs):
            self.asked.append(url)
            for start, outcome in self.gets.items():
                if url.startswith(start):
                    if isinstance(outcome, BaseException):
                        raise outcome
                    return outcome if isinstance(outcome, FakeResponse) else FakeResponse(outcome)
            return door_get(url, **kwargs)
        monkeypatch.setattr(requests, "get", get)

    def _put(self, url, data=None, headers=None, timeout=None, **options):
        self.puts.append((url, data, headers))
        self.options.append(options)
        outcome = self.outcomes.pop(0) if self.outcomes else 200
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, FakeResponse):
            return outcome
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
    try:
        code = _main(monkeypatch, entry, *argv)
    except KeyboardInterrupt:                   # out of the script: a bare interrupt
        code = 130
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
    assert "--pay-again" in said and "is a new purchase" not in said
    assert out["upload"] == {"record": path, "command": None}


@ENTRIES
@pytest.mark.parametrize("body", NO_PLACE)
def test_a_plain_upload_after_a_paid_answer_naming_no_place_stops(
        door, storage, monkeypatch, capsys, entry, body):  # noqa: F811
    door.paid.append(NO_PLACE[body])
    assert _run(monkeypatch, capsys, entry, *storage.argv)[0] == 1
    door.quotes, door.txids = 1, ["34" * 32]
    door.paid.append(_paid())
    path = str(_closed_path())
    for _ in range(2):
        code, out, said = _run(monkeypatch, capsys, entry, *storage.argv)
        assert code == 1 and len(door.actions) == 1 and storage.puts == []
        assert f"payment {TXID}" in said and path in said and "--pay-again" in said
        assert "named no place to put the file" in said
        assert out["upload"] == {"record": path, "command": None}
    # The payer's own word buys another.
    assert _run(monkeypatch, capsys, entry, *storage.argv, "--pay-again")[0] == 0
    assert len(door.actions) == 2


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
    assert "uploadURL" not in record["upload"] and "file" not in record["upload"]
    assert "identity_key" not in record and "request_sha256" not in record
    assert "5ec7e7" not in _closed_path().read_text()
    # Given: the same upload is a new purchase, as before.
    door.quotes, door.txids = 1, ["34" * 32]
    door.paid.append(_paid())
    monkeypatch.setattr(requests, "put", storage._put)
    assert _run(monkeypatch, capsys, "cli", *storage.argv)[0] == 0
    assert len(door.actions) == 2


# --- a stored file's result, until it has been given ------------------------------------

@ENTRIES
@pytest.mark.parametrize("where", ["the manifest", "the address"])
def test_an_interrupt_after_the_file_is_stored_ends_with_its_result(
        door, storage, monkeypatch, capsys, entry, where):  # noqa: F811
    door.paid.append(_paid())
    at = test_payment_status.MANIFEST if where == "the manifest" else STORAGE
    storage.gets[at] = KeyboardInterrupt()
    code, out, said = _run(monkeypatch, capsys, entry, *storage.argv)
    path = str(_closed_path())
    command = str(payment._recovery_command(_closed_path(), "retry-upload"))
    assert code == 0 and out["status"] == "success" and out["objectKey"] == "cdn/id1"
    assert out["publicURL"] == (None if where == "the manifest" else STORAGE)
    assert out["upload"] == {"record": path, "command": command} and command in said
    # The same upload gives the whole result, sends nothing and pays nothing.
    storage.gets = {STORAGE: 200}
    code, out, said = _run(monkeypatch, capsys, entry, *storage.argv)
    assert code == 0 and out["publicURL"] == STORAGE and out["verified"] is True
    assert "upload" not in out and "makes no payment" in said
    assert len(storage.puts) == 1 and len(door.actions) == 1
    # It has been given: the next one is a new purchase.
    door.quotes, door.txids = 1, ["34" * 32]
    door.paid.append(_paid())
    assert _run(monkeypatch, capsys, entry, *storage.argv)[0] == 0 and len(door.actions) == 2


class Killed(BaseException):
    """The run ends here, with nothing after it."""


@ENTRIES
@pytest.mark.parametrize("again", ["upload", "retry-upload"])
def test_a_run_killed_after_the_file_is_stored_leaves_its_result_in_the_record(
        door, storage, monkeypatch, capsys, entry, again):  # noqa: F811
    door.paid.append(_paid(amount=7))
    storage.gets[test_payment_status.MANIFEST] = Killed()
    with pytest.raises(Killed):
        _run(monkeypatch, capsys, entry, *storage.argv)
    assert "5ec7e7" not in _closed_path().read_text()
    storage.gets = {STORAGE: 200}
    storage.file.touch()
    argv = storage.argv if again == "upload" else ["retry-upload", str(_closed_path())]
    code, out, _ = _run(monkeypatch, capsys, entry, *argv)
    assert code == 0 and out["publicURL"] == STORAGE and out["amountSats"] == 7
    assert out["fileSize"] == 5 and out["contentType"] == "text/plain"
    assert len(storage.puts) == 1 and len(door.actions) == 1


@ENTRIES
def test_retry_upload_gives_a_stored_file_s_result_every_time(
        door, storage, monkeypatch, capsys, entry):  # noqa: F811
    door.paid.append(_paid())
    code, first, _ = _run(monkeypatch, capsys, entry, *storage.argv)
    assert code == 0
    storage.file.unlink()                           # it needs the record only
    for _ in range(2):
        code, out, _ = _run(monkeypatch, capsys, entry, "retry-upload", str(_closed_path()))
        when = "This is the answer to the payment made at 1970-01-01T00:16:40Z, 0 s ago. "
        assert code == 0 and out == dict(first, paid_at="1970-01-01T00:16:40Z", paid_ago="0 s",
                                         message=when + first["message"])
    assert len(storage.puts) == 1 and len(door.actions) == 1


@ENTRIES
def test_a_result_with_no_address_is_kept_and_the_same_upload_can_name_one(
        door, storage, monkeypatch, capsys, entry):  # noqa: F811
    r2 = _slot_url(1000).replace("storage.example.test", "acct.r2.cloudflarestorage.com")
    door.paid.append(_paid(r2))
    code, out, _ = _run(monkeypatch, capsys, entry, *storage.argv)
    assert code == 0 and out["publicURL"] is None and "--public-base" in out["note"]
    code, out, _ = _run(monkeypatch, capsys, entry, *storage.argv, "--public-base",
                        "https://files.example.test")
    assert code == 0 and out["publicURL"] == "https://files.example.test/cdn/id1"
    assert len(storage.puts) == 1 and len(door.actions) == 1


@ENTRIES
@pytest.mark.parametrize("again", ["upload", "retry-upload"])
def test_an_expired_place_whose_file_is_at_its_address_is_the_result(
        door, storage, monkeypatch, capsys, entry, again):  # noqa: F811
    door.paid.append(_paid())
    storage.outcomes.append(requests.Timeout("the answer was lost"))
    assert _run(monkeypatch, capsys, entry, *storage.argv)[0] == 1
    door.now[0] = 1000 + LIVES
    storage.gets = {STORAGE: FileResponse(b"hello")}
    argv = storage.argv if again == "upload" else ["retry-upload", str(_closed_path())]
    code, out, said = _run(monkeypatch, capsys, entry, *argv)
    assert code == 0 and out["publicURL"] == STORAGE and out["verified"] is True
    assert "is a new purchase" not in said
    assert len(storage.puts) == 1 and len(door.actions) == 1


# --- the hosting that was paid for ends ---------------------------------------------------

def _no_statement(**more):
    """A paid answer whose headers do not say when the hosting ends."""
    return answer(200, {"uploadURL": _slot_url(1000), "requiredHeaders": {}, "amount": 5, **more})


@ENTRIES
def test_a_place_is_not_used_after_the_hosting_paid_for_has_ended(
        door, storage, monkeypatch, capsys, entry):  # noqa: F811
    door.paid.append(_no_statement())
    storage.outcomes.append(requests.ConnectionError("dropped"))
    assert _run(monkeypatch, capsys, entry, *storage.argv)[0] == 1
    door.now[0] = 1000 + 3600
    storage.gets = {STORAGE: FileResponse(b"hello")}    # past its hosting, a file there is not the result
    code, out, said = _run(monkeypatch, capsys, entry, "retry-upload", str(_closed_path()))
    assert code == 1 and len(storage.puts) == 1
    assert "expired at 1970-01-01 01:16:40 UTC" in said and "is a new purchase" in said
    assert out["upload"] == {"record": str(_closed_path()), "command": None}
    door.quotes, door.txids = 1, ["34" * 32]
    door.paid.append(_no_statement())
    code, out, said = _run(monkeypatch, capsys, entry, *storage.argv)
    assert code == 0 and len(door.actions) == 2 and "expired at 1970-01-01 01:16:40" in said
    assert out["hostedUntil"] == "1970-01-01T02:16:40Z"


STATED = {"x-amz-meta-custom-time": "1970-01-01T00:55:00.000Z",
          "X-Goog-Custom-Time": "1970-01-01T00:55:00Z"}


@ENTRIES
@pytest.mark.parametrize("again", ["upload", "retry-upload"])
@pytest.mark.parametrize("header", [None, *STATED])
def test_a_resumed_send_says_when_the_hosting_ends(
        door, storage, monkeypatch, capsys, entry, again, header):  # noqa: F811
    paid = _no_statement(requiredHeaders={header: STATED[header]}) if header else _no_statement()
    door.paid.append(paid)
    storage.outcomes.append(500)
    assert _run(monkeypatch, capsys, entry, *storage.argv)[0] == 1
    door.now[0] = 1000 + 1200
    argv = storage.argv if again == "upload" else ["retry-upload", str(_closed_path())]
    code, out, said = _run(monkeypatch, capsys, entry, *argv)
    # The door's own statement (five minutes past the end, by its protocol) comes first.
    ends = "00:50:00" if header else "01:16:40"
    assert code == 0 and out["hostedUntil"] == f"1970-01-01T{ends}Z"
    assert f"ends at 1970-01-01 {ends} UTC" in out["message"] and out["message"] in said


def test_the_hosting_is_counted_from_the_payment_not_from_a_later_answer(
        door, storage, monkeypatch, capsys):  # noqa: F811
    door.manifest = None
    door.paid.append(answer(409, {"code": "ERR_PAYMENT_REPLAYED"}))
    assert _run(monkeypatch, capsys, "cli", *storage.argv)[0] == 1
    door.now[0] += 120
    door.paid.append(_no_statement())
    pending = str(payment.PENDING_DIR / f"{TXID}.json")
    assert _run(monkeypatch, capsys, "cli", "retry-payment", pending)[0] == 0
    kept = _closed(None)[0]["upload"]
    assert kept["paid_at"] == 1000 and kept["hosted_until"] == 1000 + 3600


@pytest.mark.parametrize("stated", ["soon", "", "9999-99-99T00:00:00Z", None, 5])
def test_a_statement_of_the_hosting_s_end_that_cannot_be_read_leaves_the_helper_s_own(
        door, storage, monkeypatch, capsys, stated):  # noqa: F811
    door.paid.append(_no_statement(requiredHeaders={"x-amz-meta-custom-time": stated}))
    code, out, _ = _run(monkeypatch, capsys, "cli", *storage.argv)
    assert code == 0 and out["hostedUntil"] == "1970-01-01T01:16:40Z"


def test_a_retention_no_calendar_holds_does_not_lose_the_result(
        door, storage, monkeypatch, capsys):  # noqa: F811
    door.paid.append(_no_statement())
    code, out, _ = _run(monkeypatch, capsys, "cli", *storage.argv[:3], str(10**30))
    assert code == 0 and out["hostedUntil"] is None and out["publicURL"] == STORAGE


# --- the small rules ----------------------------------------------------------------------

@ENTRIES
def test_the_send_follows_no_redirect(door, storage, monkeypatch, capsys, entry):  # noqa: F811
    door.paid.append(_paid())
    storage.outcomes.append(302)
    code, out, _ = _run(monkeypatch, capsys, entry, *storage.argv)
    assert code == 1 and out["upload"]["command"]
    assert storage.options == [{"allow_redirects": False}]


@ENTRIES
def test_a_storage_answer_that_repeats_the_signed_address_is_said_without_it(
        door, storage, monkeypatch, capsys, entry):  # noqa: F811
    door.paid.append(_paid(STORAGE + "?X-Amz-Signature=5ec7e7"))
    storage.outcomes.append(FakeResponse(403, {"at": STORAGE + "?X-Amz-Signature=5ec7e7"}))
    code, _, said = _run(monkeypatch, capsys, entry, *storage.argv)
    assert code == 1 and "PUT to storage failed: HTTP 403" in said and "5ec7e7" not in said


@ENTRIES
@pytest.mark.parametrize("stored", [False, True])
def test_the_public_address_named_on_the_first_run_is_kept_for_the_next(
        door, storage, monkeypatch, capsys, entry, stored):  # noqa: F811
    door.paid.append(_paid())
    base = "https://files.example.test"
    if stored:
        storage.gets[base] = KeyboardInterrupt()
    else:
        storage.outcomes.append(500)
    _run(monkeypatch, capsys, entry, *storage.argv, "--public-base", base)
    storage.gets = {}
    code, out, _ = _run(monkeypatch, capsys, entry, *storage.argv)
    assert code == 0 and out["publicURL"] == base + "/cdn/id1" and len(door.actions) == 1


@ENTRIES
@pytest.mark.parametrize("state", ["live", "expired", "stored"])
def test_retry_upload_makes_no_wallet_call(door, storage, monkeypatch, capsys, entry,
                                           state):  # noqa: F811
    door.paid.append(_paid())
    storage.outcomes.append(200 if state == "stored" else 500)
    _run(monkeypatch, capsys, entry, *storage.argv)
    if state == "expired":
        door.now[0] = 1000 + LIVES
    calls = []
    monkeypatch.setattr(requests, "post", lambda url, **kwargs: calls.append(url))
    monkeypatch.setattr(requests, "request", lambda method, url, **kwargs: calls.append(url))
    payment.get_public_key.__globals__["reset_identity_cache"]()    # no identity remembered
    code, _, _ = _run(monkeypatch, capsys, entry, "retry-upload", str(_closed_path()))
    assert code == (1 if state == "expired" else 0) and calls == []


@ENTRIES
@pytest.mark.parametrize("stored", [False, True])
def test_a_record_of_another_wallet_identity_is_never_taken_up(
        door, storage, monkeypatch, capsys, use_wallet, entry, stored):  # noqa: F811
    door.paid.append(_paid())
    if stored:
        storage.gets[test_payment_status.MANIFEST] = KeyboardInterrupt()
    else:
        storage.outcomes.append(500)
    _run(monkeypatch, capsys, entry, *storage.argv)
    storage.gets = {}
    use_wallet("http://localhost:3322")
    door.quotes, door.txids = 1, ["34" * 32]
    door.paid.append(_paid(_slot_url(1000).replace("id1", "id2")))
    code, out, said = _run(monkeypatch, capsys, entry, *storage.argv)
    assert code == 0 and out["objectKey"] == "cdn/id2" and len(door.actions) == 2
    assert TXID not in said


def test_a_live_place_is_for_its_own_file_not_another_of_the_same_size(
        door, storage, monkeypatch, capsys):  # noqa: F811
    door.paid.append(_paid())
    storage.outcomes.append(500)
    assert _run(monkeypatch, capsys, "cli", *storage.argv)[0] == 1
    other = storage.file.with_name("other.txt")
    other.write_bytes(b"world")
    door.quotes, door.txids = 1, ["34" * 32]
    door.paid.append(_paid(_slot_url(1000).replace("id1", "id2")))
    code, out, _ = _run(monkeypatch, capsys, "cli", "upload", str(other), SERVER, "60")
    assert code == 0 and out["objectKey"] == "cdn/id2" and len(door.actions) == 2
    # The first file still goes to its own place.
    code, out, _ = _run(monkeypatch, capsys, "cli", *storage.argv)
    assert code == 0 and out["objectKey"] == "cdn/id1" and len(door.actions) == 2
    assert [put[1] for put in storage.puts] == [b"hello", b"world", b"hello"]


@ENTRIES
def test_the_place_in_a_kept_answer_is_in_the_record_while_a_refund_waits(
        door, storage, monkeypatch, capsys, entry):  # noqa: F811
    from test_payment_status_fold import _refusing_wallet
    _refusing_wallet(monkeypatch)
    door.paid.append(answer(409, {"code": "ERR_PAYMENT_REPLAYED"}))
    door.status.append(answer(200, {"txid": TXID, "state": "served", "refund": RECEIPT,
                                    "answer": {"status": 200, "body": _paid()[1]}}))
    storage.outcomes.append(500)
    assert _run(monkeypatch, capsys, entry, *storage.argv)[0] == 1
    (record,) = _open(None)
    assert record["upload"]["uploadURL"] == _slot_url(1000)
    pending = str(payment.PENDING_DIR / f"{TXID}.json")
    assert _run(monkeypatch, capsys, entry, "retry-upload", pending)[0] == 0
    assert len(door.actions) == 1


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
    assert "5ec7e7" not in said and out.get("uploadURL", STORAGE) == STORAGE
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
