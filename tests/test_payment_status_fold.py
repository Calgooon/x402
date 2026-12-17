"""1.1.9, the second fold: no refund link a door names is dropped; a payment the door
served with no answer kept is not bought again by a plain `pay`; and the small rules
(the signer, the waits, the floor, a kept status, a printable link, a job's fields, a
delivered job's one read, a refund that cannot be saved).

The same faked door as tests/test_payment_status.py.  No socket is reached.
"""
from __future__ import annotations

import hashlib
import json

import pytest
import requests

from conftest import KEY_A, FakeResponse
from lib import payment, payment_status
from test_payment_status import (JOB, KEPT, POLL, RECEIPT, SERVED, SERVER, TXID, URL,
                                 _closed, _left_open, _open, _pay, _pay_later, answer,
                                 door)  # noqa: F401  (the fixture)

OWED_LINK = "/owed/upstream" + TXID
OWED = {"claim_id": "upstream" + TXID, "owed_url": OWED_LINK}
UNSETTLED = answer(503, {"settled": False, "retryable": True, "claim_id": OWED["claim_id"]})
UNKEPT = {"txid": TXID, "state": "served", "kept_at": 1, "answer_kept": False,
          "detail": "answer larger than 2 MiB; not kept"}
LOST = f"/owed/lost{TXID}"
UNCONFIRMED = {"txid": TXID, "state": "unconfirmed", "present_again": True, "owed_url": LOST}


def _refusing_wallet(monkeypatch):
    original = requests.post

    def post(url, **kwargs):
        if url.endswith("/internalizeAction"):
            return FakeResponse(body={"accepted": False})
        return original(url, **kwargs)

    monkeypatch.setattr(requests, "post", post)


# --- fix 1: a refund link the door names is never dropped ----------------------------------

@pytest.mark.parametrize("beside", ["served", "job"])
def test_a_refund_owed_not_settled_keeps_its_link_in_the_record_and_on_stdout(door, beside):
    door.status.append(answer(200, dict(SERVED if beside == "served" else JOB, refund_owed=OWED)))
    door.owed.append(UNSETTLED)
    result = _pay(door)
    assert len(door.asked(SERVER + OWED_LINK)) == 1 and door.imports == []
    assert result.refund_result == {"processed": False, "owed_url": SERVER + OWED_LINK}
    (record,) = _closed(door)
    assert record["door_routes"]["owed_url"] == SERVER + OWED_LINK


def test_a_refund_owed_not_settled_is_on_the_data_channel(door, monkeypatch, capsys):
    """A caller that reads only stdout sees that a refund is owed, and where."""
    from test_reviewed_sequences import _main
    door.paid.extend([answer(409, {"code": "ERR_PAYMENT_REPLAYED"})])
    door.status.append(answer(200, dict(SERVED, refund_owed=OWED)))
    door.owed.append(UNSETTLED)
    _main(monkeypatch, "helpers", "pay", "POST", URL, '{"input": "hello"}')
    out = json.loads(capsys.readouterr().out)
    assert out["refund"] == {"processed": False, "owed_url": SERVER + OWED_LINK}


# --- fix 2: every stop that leaves a record open names the door's refund link ---------------

def test_an_open_stop_names_the_refund_link_the_route_gave(door):
    owed = {"txid": TXID, "state": "owed", "retryable": True, "owed_url": "/owed/paid" + TXID}
    door.status.extend([answer(503, owed, headers={"Retry-After": "1"})] * 30)
    with pytest.raises(payment.PaymentError) as stop:
        _pay(door)
    assert f'owed_url "{SERVER}/owed/paid{TXID}"' in str(stop.value)
    (record,) = _open(door)
    assert record["door_routes"]["owed_url"] == f"{SERVER}/owed/paid{TXID}"


def test_unconfirmed_after_the_quote_asks_its_owed_link_once_and_a_paid_refund_closes(door):
    asked, sends = _left_open(door, "first run stopped")
    door.status.extend([answer(200, UNCONFIRMED)] * 30)
    door.owed.append(answer(200, {"settled": True, "refund": RECEIPT}))
    with pytest.raises(payment.PaymentError) as stop:
        _pay_later(door)
    assert len(door.asked()) == asked + 1 and len(door.asked(SERVER + LOST)) == 1
    assert len(door.imports) == 1 and "your wallet took it in" in str(stop.value)
    assert _open(door) == [] and _closed(door)[0]["state"] == "refunded"
    assert len(door.actions) == 1 and len([r for r in door.requests if r[1] == URL]) == sends


@pytest.mark.parametrize("then", ["pay", "retry-payment"])
def test_unconfirmed_after_the_quote_whose_owed_link_pays_nothing_names_it(door, then):
    asked, sends = _left_open(door, "first run stopped")
    door.status.extend([answer(200, UNCONFIRMED)] * 30)
    door.owed.append(answer(503, {"settled": False, "retryable": True}))
    with pytest.raises(payment.PaymentError) as stop:
        if then == "pay":
            _pay_later(door)
        else:
            payment.retry_payment(payment.PENDING_DIR / f"{TXID}.json")
    assert len(door.asked()) == asked + 1 and len(door.asked(SERVER + LOST)) == 1
    assert f'owed_url "{SERVER}{LOST}"' in str(stop.value)
    assert door.imports == [] and len(_open(door)) == 1 and len(door.actions) == 1


# --- fix 3: served with no answer kept is not bought again by a plain `pay` ---------------

def test_served_not_kept_then_a_plain_pay_twice_pays_nothing_and_pay_again_buys_once(door):
    door.status.append(answer(200, UNKEPT))
    with pytest.raises(payment.PaymentError):
        _pay(door)
    sends = len([r for r in door.requests if r[1] == URL])
    door.quotes = 3                                      # a quote would be given if asked
    for _ in range(2):
        with pytest.raises(payment.PaymentError) as stop:
            _pay_later(door)
        assert len(door.actions) == 1                    # no new payment
        assert len([r for r in door.requests if r[1] == URL]) == sends     # no new quote
        text = str(stop.value)
        assert "served" in text and "keeps no copy of the answer" in text
        assert "--pay-again" in text
    door.txids.append("34" * 32)
    door.paid.append(answer(200, {"ok": True}))
    result = payment.paid_request("POST", URL, body='{"input": "hello"}', pay_again=True)
    assert json.loads(result.text) == {"ok": True} and len(door.actions) == 2
    assert [r for r in _closed(door) if r["state"] == "served-not-kept"][0]["bought_again_at"]


def test_a_served_and_answered_request_is_still_a_new_purchase(door):
    door.status.append(answer(200, SERVED))
    _pay(door)
    door.quotes = 1
    door.txids.append("34" * 32)
    door.paid.append(answer(200, {"ok": True}))
    result = _pay_later(door)
    assert json.loads(result.text) == {"ok": True} and len(door.actions) == 2


# --- note 4: the answer's signer is the record's own door key ------------------------------

def _rekey(door):
    path = payment.PENDING_DIR / f"{TXID}.json"
    record = json.loads(path.read_text())
    record["server_identity_key"] = KEY_A                # the door that was paid had this key
    path.write_text(json.dumps(record))
    return path, record


def test_an_answer_signed_by_the_session_s_key_but_not_the_record_s_is_no_answer(door):
    asked, _ = _left_open(door, "bounds ran out")
    _rekey(door)
    door.status.extend([answer(200, SERVED)] * 30)
    with pytest.raises(payment.PaymentError):
        _pay_later(door)
    assert len(_open(door)) == 1 and _closed(door) == []


def test_the_owed_link_s_answer_is_checked_for_the_record_s_door_key(door):
    _left_open(door, "bounds ran out")
    path, record = _rekey(door)
    door.owed.append(answer(200, {"settled": True, "refund": RECEIPT}))
    assert payment_status._redeem_owed(record, SERVER + OWED_LINK) is None
    assert door.imports == []


# --- note 5: while it waits the helper says so -------------------------------------------

def test_each_wait_is_said_on_the_message_channel(door, capsys):
    owed = {"txid": TXID, "state": "owed", "retryable": True}
    door.status.extend([answer(503, owed, headers={"Retry-After": "7"})] * 2 + [
        answer(200, SERVED)])
    _pay(door)
    err = capsys.readouterr().err
    assert "asked service.example.test what happened to it 1 of 20 times" in err
    assert "asked service.example.test what happened to it 2 of 20 times" in err
    assert err.count("asks again in 7 seconds") == 2


def test_a_second_pay_that_meets_the_lock_says_the_first_is_asking_the_door(door, monkeypatch):
    _left_open(door, "bounds ran out")
    from lib.metanet import get_identity_key
    identity = get_identity_key()
    key = payment.request_key("POST", URL, payment.request_digest(
        payment._normal_body('{"input": "hello"}')))
    lock = payment._RecordLock("request-" + hashlib.sha256(
        json.dumps([identity, *key]).encode("utf-8")).hexdigest())
    assert lock.acquire()
    monkeypatch.setattr(payment, "REQUEST_LOCK_WAIT", 0)
    try:
        with pytest.raises(payment.PaymentError) as stop:
            _pay_later(door)
    finally:
        lock.release()
    text = str(stop.value)
    assert "asking" in text and "already made" in text and "starting" not in text


# --- note 6: a floor of one second between questions -------------------------------------

@pytest.mark.parametrize("after", ["0", "-5", "soon"])
def test_a_retry_after_of_zero_negative_or_unreadable_waits_at_least_a_second(door, after):
    owed = {"txid": TXID, "state": "owed", "retryable": True}
    door.status.extend([answer(503, owed, headers={"Retry-After": after})] * 3 + [
        answer(200, SERVED)])
    _pay(door)
    assert len(door.asked()) == 4
    assert min(door.sleeps[-3:]) >= payment_status.BOUNDS.shortest_wait == 1


# --- note 7: a kept answer's status -----------------------------------------------------

@pytest.mark.parametrize("status", [201, 204, 302])
def test_a_kept_answer_is_returned_with_the_status_the_door_kept(door, status):
    door.status.append(answer(200, dict(SERVED, answer={"status": status, "body": KEPT})))
    result = _pay(door)
    assert result.status_code == status and json.loads(result.text) == KEPT
    assert _closed(door)[0]["state"] == "delivered"


@pytest.mark.parametrize("status", [400, 500, True, "200"])
def test_a_kept_answer_with_a_status_the_door_does_not_keep_is_not_read(door, status):
    door.status.append(answer(200, dict(SERVED, answer={"status": status, "body": KEPT})))
    with pytest.raises(payment.PaymentError):
        _pay(door)
    assert len(_open(door)) == 1


# --- note 8: a link is printable ASCII ---------------------------------------------------

@pytest.mark.parametrize("link", ["/status/a\u0085b", "/status/a\u009bb", "/status/‮ab",
                                  "/status/a​b", "/status/café"])
def test_door_link_takes_printable_ascii_only(link):
    assert payment_status.door_link({"server": SERVER}, link) is None


# --- note 9: a job's fields ---------------------------------------------------------------

@pytest.mark.parametrize("body", [
    {"txid": TXID, "state": "job"},
    {"txid": TXID, "state": "job", "job_id": ""},
    {"txid": TXID, "state": "job", "job_id": 7, "poll_url": "/status/job1"},
    {"state": "job", "job_id": "job1", "poll_url": "/status/job1"},
], ids=["no job_id", "empty job_id", "job_id not text", "no txid"])
def test_a_job_needs_its_id_and_the_record_s_txid(door, body):
    door.status.append(answer(200, body))
    with pytest.raises(payment.PaymentError):
        _pay(door)
    assert len(_open(door)) == 1 and _closed(door) == []


@pytest.mark.parametrize("state", ["served", "refunded", "not_credited"])
def test_a_final_word_with_no_txid_is_not_read(door, state):
    body = {"served": dict(SERVED), "refunded": {"state": "refunded", "receipt_kept": False},
            "not_credited": {"state": "not_credited", "detail": "x"}}[state]
    body.pop("txid", None)
    door.status.append(answer(200, body))
    with pytest.raises(payment.PaymentError) as stop:
        _pay(door)
    assert "does not read" in str(stop.value) and len(_open(door)) == 1


# --- note 10: a delivered job's one read: only 200 is the answer --------------------------

def test_a_delivered_job_whose_poll_link_answers_202_is_not_the_answer(door):
    door.status.append(answer(200, dict(UNKEPT, poll_url="/status/job1",
                                        detail="delivered by the job")))
    door.polls.append(answer(202, {"status": "processing"}))
    with pytest.raises(payment.PaymentError) as stop:
        _pay(door)
    assert "keeps no copy of the answer" in str(stop.value) and f"auth GET {POLL}" in str(
        stop.value)
    assert _closed(door)[0]["state"] == "served-not-kept"


# --- note 11: a refused refund whose record cannot be saved is printed --------------------

def test_a_refused_refund_whose_record_cannot_be_saved_is_printed_and_names_no_file(
        door, monkeypatch, capsys):
    _refusing_wallet(monkeypatch)
    door.status.append(answer(200, {"txid": TXID, "state": "refunded", "refund": RECEIPT}))
    original = payment._save_pending
    calls = []

    def save(record, path=None):
        if "response" in record and path is not None and path.parent == payment.PENDING_DIR:
            calls.append(path)
            raise OSError("disk full")
        return original(record, path)

    monkeypatch.setattr(payment, "_save_pending", save)
    with pytest.raises(payment.PaymentError) as stop:
        _pay(door)
    err = capsys.readouterr().err
    assert calls and RECEIPT["transaction"] in err and RECEIPT["txid"] in err
    assert "import-refund" not in str(stop.value)


def test_a_stop_kept_open_for_import_refund_names_the_refund_link_too(door, monkeypatch):
    _refusing_wallet(monkeypatch)
    door.status.append(answer(200, dict(UNKEPT, refund=RECEIPT, refund_owed=OWED)))
    door.owed.append(UNSETTLED)
    with pytest.raises(payment.PaymentError) as stop:
        _pay(door)
    assert "import-refund" in str(stop.value)
    assert f'owed_url "{SERVER}{OWED_LINK}"' in str(stop.value) and len(_open(door)) == 1
