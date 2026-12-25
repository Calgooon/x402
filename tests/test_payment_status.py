"""1.1.9: after a paid call with no signed final answer, the helper asks the door
what happened to the payment (``GET /payments/{txid}``) and acts on it.

Every row of ``payment_status.STATUS_ANSWERS`` runs through ``paid_request`` (and
``retry_payment``) against a faked door whose answers have the route's real
shapes: ``served`` and ``not_known`` as a door answered them under the local
runtime, the rest as the door's code builds them.  Then the answers a door
should never give.  No socket is reached (conftest refuses every connect).
"""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import pytest
import requests

from conftest import KEY_A, SERVER_KEY, FakeResponse, atomic_tx
from lib import auth_request, payment, payment_status
from lib.headers import filter_signable_headers
from lib.serialize import serialize_response

TXID = "12" * 32
ASK_DOOR = payment._ask_door
SERVER = "https://service.example.test"
URL = SERVER + "/paid"
ROUTE = f"{SERVER}/payments/{TXID}"
MANIFEST = SERVER + "/.well-known/x402-info"
REFUND_BEEF, REFUND_TXID = atomic_tx(b"refund")
RECEIPT = {"transaction": REFUND_BEEF, "derivationPrefix": "rp",
           "derivationSuffix": "rs", "senderIdentityKey": SERVER_KEY, "satoshis": 3,
           "txid": REFUND_TXID}
# The kept answer, as a door returned it under the local runtime (witness logs).
KEPT = {"payment": {"accepted": True, "satoshis_paid": 5, "txid": TXID},
        "result": {"content": "# Witness page\n\nThe kept answer, byte for byte.",
                   "title": "Witness page", "url": "https://example.com/", "word_count": 9}}
SERVED = {"answer": {"body": KEPT, "status": 200}, "kept_at": 1797484395217, "state": "served",
          "txid": TXID}
NOT_KNOWN = {"state": "not_known", "txid": TXID}


def answer(status, body, signed=True, headers=None):
    return (status, body, signed, headers or {})


class Door:
    """A door that quotes, takes the payment, and answers its status route, a job's
    poll link and an owed link from queues.  Every request is kept."""

    def __init__(self, net, monkeypatch, tmp_path):
        monkeypatch.setattr(payment, "PENDING_DIR", tmp_path / "pending")
        self.now = [1000.0]
        self.sleeps = []
        monkeypatch.setattr(payment.time, "time", lambda: self.now[0])
        monkeypatch.setattr(payment.time, "sleep", self._sleep)
        self.actions, self.imports = [], []
        self.paid, self.status, self.polls, self.owed = [], [], [], []
        self.requests = []          # (method, url, x-bsv-payment)
        self.manifest = {"capabilities": {"paymentStatus": "/payments/{txid}"}}
        self.manifest_reads = 0
        self.txids = []             # what createAction makes next (TXID when empty)
        self.quotes = 0             # later unpaid requests to URL answered with a fresh 402
        self.net = net
        original_post = net.post

        def post(url, **kwargs):
            if url.endswith("/createAction"):
                self.actions.append(kwargs["json"])
                return FakeResponse(body={"txid": self.txids.pop(0) if self.txids else TXID,
                                          "tx": [1, 2, 3]})
            if url.endswith("/internalizeAction"):
                self.imports.append(kwargs["json"])
                return FakeResponse(body={"accepted": True})
            return original_post(url, **kwargs)

        monkeypatch.setattr(requests, "post", post)
        monkeypatch.setattr(auth_request, "_call", lambda method, params: {
            "valid": hashlib.sha256(bytes(params["data"])).digest() == bytes(params["signature"])})
        monkeypatch.setattr(requests, "request", self._request)
        original_get = net.get

        def get(url, **kwargs):
            if url == MANIFEST:
                self.manifest_reads += 1
                net.gets.append(url)
                if self.manifest is None:
                    return FakeResponse(404, {"error": "not found"})
                return FakeResponse(200, self.manifest)
            return original_get(url, **kwargs)

        monkeypatch.setattr(requests, "get", get)

    def _sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now[0] += seconds

    def _request(self, method, url, headers, data, timeout, **options):
        self.requests.append((method, url, headers.get("x-bsv-payment")))
        first = len([r for r in self.requests if r[1] == URL]) == 1
        if url == URL and not first and self.quotes and headers.get("x-bsv-payment") is None:
            self.quotes -= 1
            first = True
        if url == URL and first:
            status, body, signed, extra = answer(402, {"payment": "required"})
            extra = {"x-bsv-payment-version": "1.0", "x-bsv-payment-satoshis-required": "5",
                     "x-bsv-payment-derivation-prefix": "test-quote",
                     "x-bsv-payment-transports": "header,multipart"}
        else:
            queue = (self.paid if url == URL else self.status if url == ROUTE
                     else self.polls if "/status/" in url else self.owed if "/owed/" in url
                     else None)
            assert queue is not None, f"the helper asked {url}"
            outcome = queue.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            status, body, signed, extra = outcome
            extra = dict(extra)
        response = requests.Response()
        response.status_code = status
        response.url = url
        response._content = (body if isinstance(body, bytes) else
                             json.dumps(body).encode() if body is not None else b"")
        from lib.session import load_session
        response.headers.update({
            "x-bsv-auth-request-id": headers["x-bsv-auth-request-id"],
            "x-bsv-auth-identity-key": extra.pop("identity", SERVER_KEY),
            "x-bsv-auth-your-nonce": load_session(SERVER).client_nonce_b64,
            "x-bsv-auth-nonce": base64.b64encode(b"n" * 32).decode(), **extra})
        if signed:
            rid = base64.b64decode(headers["x-bsv-auth-request-id"])
            payload = serialize_response(rid, status, filter_signable_headers(response.headers),
                                         response.content or None)
            response.headers["x-bsv-auth-signature"] = hashlib.sha256(payload).hexdigest()
        return response

    def asked(self, url=ROUTE):
        return [r for r in self.requests if r[1] == url]

    def payments_presented(self):
        return [r[2] for r in self.requests if r[1] == URL and r[2]]


@pytest.fixture
def door(net, monkeypatch, tmp_path):
    return Door(net, monkeypatch, tmp_path)


def _open(door):
    files = sorted(payment.PENDING_DIR.glob("*.json"))
    return [json.loads(f.read_text()) for f in files]


def _closed(door):
    folder = payment.PENDING_DIR.parent / "closed"
    return [json.loads(f.read_text()) for f in sorted(folder.glob("*.json"))] if folder.is_dir() \
        else []


# The paid calls that end with no signed final answer.
TRIGGERS = {
    "409": [answer(409, {"code": "ERR_PAYMENT_REPLAYED", "message": "presented twice"})],
    "expired after a lost answer": [requests.ConnectionError("lost"),
                                    answer(400, {"code": "ERR_QUOTE_EXPIRED"})],
    "signed 500": [answer(500, {"code": "ERR_INTERNAL", "message": "upstream failed"})],
    "unsigned 502": [answer(502, None, signed=False)] * 4,
    "no answer": [requests.ConnectionError("lost")] * 4,
}


def _pay(door, trigger="409", then=()):
    door.paid.extend(TRIGGERS[trigger])
    door.paid.extend(then)
    return payment.paid_request("POST", URL, body='{"input": "hello"}')


# --- 1. No field: exactly what 1.1.8 does --------------------------------------------------

def _run(net, monkeypatch, tmp_path, capsys, trigger, manifest, ask):
    d = Door(net, monkeypatch, tmp_path)
    d.manifest = manifest
    from lib import session as session_mod
    monkeypatch.setattr(session_mod, "SESSION_DIR", tmp_path / "sessions")   # both shake hands
    drawn = iter(range(10_000))                 # the same random draws in both runs
    monkeypatch.setattr(payment.os, "urandom",
                        lambda n: hashlib.sha256(str(next(drawn)).encode()).digest()[:n].ljust(n, b"0"))
    if not ask:
        monkeypatch.setattr(payment, "_ask_door", lambda record, path: None)
    try:
        result = _pay(d, trigger)
        said = ("returned", result.status_code, result.text, str(result.payment_state))
    except payment.PaymentError as exc:
        said = ("stopped", str(exc))
    out = capsys.readouterr()
    records = [{k: v for k, v in r.items()} for r in _open(d)]
    return said, out.out, out.err, records, d


@pytest.mark.parametrize("trigger", TRIGGERS)
@pytest.mark.parametrize("manifest", [None, {}, {"capabilities": {}},
                                      {"capabilities": {"paymentStatus": "/status/{txid}"}},
                                      {"capabilities": {"paymentStatus": True}}],
                         ids=["no-manifest", "empty", "no-field", "another-route", "not-a-string"])
def test_a_door_without_the_capability_gets_1_1_8_byte_for_byte(net, monkeypatch, tmp_path,
                                                                 capsys, trigger, manifest):
    """The same run with the question cut out entirely (1.1.8) and with it in place:
    the same answer or stop, the same words on both channels, the same record, and
    no question asked."""
    base = tmp_path / "a"
    asked = tmp_path / "b"
    base.mkdir()
    asked.mkdir()
    old = _run(net, monkeypatch, base, capsys, trigger, manifest, ask=False)
    monkeypatch.setattr(payment, "_ask_door", ASK_DOOR)
    new = _run(net, monkeypatch, asked, capsys, trigger, manifest, ask=True)
    same = [repr(x).replace(str(base), "X") for x in old[:4]]
    other = [repr(x).replace(str(asked), "X") for x in new[:4]]
    assert same == other
    assert new[4].asked() == [] and len(new[4].actions) == 1


# --- 2. The table, row by row --------------------------------------------------------------

@pytest.mark.parametrize("trigger", TRIGGERS)
def test_served_with_its_answer_is_the_paid_answer(door, trigger, capsys):
    door.status.append(answer(200, SERVED))
    result = _pay(door, trigger)
    assert result.status_code == 200 and result.signature_verdict == "signed"
    assert json.loads(result.text) == KEPT
    assert len(door.actions) == 1 and len(door.asked()) == 1
    assert _open(door) == [] and _closed(door)[0]["state"] == "delivered"
    assert _closed(door)[0]["door_status"]["state"] == "served"


def test_the_kept_answer_prints_as_the_paid_answer_prints(door, monkeypatch, capsys):
    """`pay` prints the kept answer on stdout as it prints a paid 200."""
    import cli
    door.paid.extend(TRIGGERS["409"])
    door.status.append(answer(200, SERVED))
    monkeypatch.setattr("sys.argv", ["cli.py", "pay", "POST", URL, '{"input": "hello"}'])
    assert cli.main() == 0
    out = capsys.readouterr().out
    assert out.startswith(json.dumps(KEPT, indent=2) + "\n")


def test_served_with_a_refund_beside_it_imports_the_receipt(door):
    door.status.append(answer(200, dict(SERVED, refund=RECEIPT)))
    result = _pay(door)
    assert json.loads(result.text) == KEPT
    assert len(door.imports) == 1 and result.refund_result["accepted"] is True
    assert _closed(door)[0]["state"] == "delivered"


def test_served_with_a_refund_owed_redeems_it_at_its_owed_link(door):
    owed = {"claim_id": "upstream" + TXID, "owed_url": "/owed/upstream" + TXID}
    door.status.append(answer(200, dict(SERVED, refund_owed=owed)))
    door.owed.append(answer(200, {"settled": True, "refund": RECEIPT}))
    result = _pay(door)
    assert door.asked(SERVER + owed["owed_url"]) and len(door.imports) == 1
    assert json.loads(result.text) == KEPT and _closed(door)[0]["state"] == "delivered"


def test_served_and_not_kept_closes_and_pays_again_only_on_the_flag(door):
    door.status.append(answer(200, {"txid": TXID, "state": "served", "kept_at": 1,
                                    "answer_kept": False,
                                    "detail": "answer larger than 2 MiB; not kept"}))
    with pytest.raises(payment.PaymentError) as stop:
        _pay(door)
    text = str(stop.value)
    assert "keeps no copy of the answer" in text and "--pay-again" in text
    assert "larger than 2 MiB" in text
    assert len(door.actions) == 1 and _closed(door)[0]["state"] == "served-not-kept"


JOB = {"txid": TXID, "state": "job", "job_id": "job1", "poll_url": "/status/job1"}
POLL = SERVER + "/status/job1"
DELIVERED_JOB = {"txid": TXID, "state": "served", "kept_at": 1, "answer_kept": False,
                 "poll_url": "/status/job1",
                 "detail": "delivered by the job; its poll link holds the answer"}


def test_a_delivered_job_reads_its_answer_from_the_poll_link_once(door):
    """One read; a 2xx is the answer, whatever words its body uses."""
    door.status.append(answer(200, DELIVERED_JOB))
    door.polls.append(answer(200, {"status": "processing", "result": {"video": "v"}}))
    result = _pay(door)
    assert json.loads(result.text) == {"status": "processing", "result": {"video": "v"}}
    assert len(door.asked(POLL)) == 1 and _closed(door)[0]["state"] == "delivered"


@pytest.mark.parametrize("polled", [answer(404, {"code": "NOT_FOUND"}),
                                    answer(503, {"retryable": True}),
                                    answer(200, {"result": "x"}, signed=False)],
                         ids=["404", "503", "unsigned"])
def test_a_delivered_job_whose_poll_link_gives_no_answer_is_served_not_kept_with_its_link(
        door, polled):
    door.status.append(answer(200, DELIVERED_JOB))
    door.polls.append(polled)
    with pytest.raises(payment.PaymentError) as stop:
        _pay(door)
    text = str(stop.value)
    assert "keeps no copy of the answer" in text and f"auth GET {POLL}" in text
    assert len(door.asked(POLL)) == 1 and len(door.asked()) == 1
    assert len(door.actions) == 1 and _closed(door)[0]["state"] == "served-not-kept"


def test_a_job_gives_back_its_acceptance_and_reads_its_poll_link_zero_times(door, capsys):
    """`job` is what the lost answer was: the job's acceptance, the paid answer; the
    record closes as a paid job acceptance closes; the helper does not read the job."""
    door.status.append(answer(200, JOB, headers={"Retry-After": "10"}))
    result = _pay(door)
    assert result.status_code == 200
    assert json.loads(result.text) == {"state": "job", "job_id": "job1", "poll_url": POLL}
    assert [r for r in door.requests if "/status/" in r[1]] == []        # zero poll requests
    assert len(door.asked()) == 1 and 10 not in door.sleeps
    assert f"auth GET {POLL}" in capsys.readouterr().err
    assert _open(door) == [] and _closed(door)[0]["state"] == "delivered"
    assert _closed(door)[0]["door_status"]["state"] == "job" and len(door.actions) == 1


def test_a_job_with_no_poll_link_gives_back_its_acceptance(door):
    door.status.append(answer(200, {"txid": TXID, "state": "job", "job_id": "job1"}))
    result = _pay(door)
    assert json.loads(result.text) == {"state": "job", "job_id": "job1"}
    assert [r for r in door.requests if r[1] not in (URL, ROUTE)] == []
    assert _closed(door)[0]["state"] == "delivered"


def test_unconfirmed_presents_the_same_payment_again_while_the_quote_is_open(door):
    door.status.append(answer(200, {"txid": TXID, "state": "unconfirmed", "present_again": True,
                                    "owed_url": f"/owed/lost{TXID}"}))
    result = _pay(door, then=[answer(200, {"ok": True})])
    presented = door.payments_presented()
    assert len(presented) == 2 and presented[0] == presented[1]
    assert len(door.actions) == 1 and json.loads(result.text) == {"ok": True}
    assert _closed(door)[0]["state"] == "delivered" and _closed(door)[0]["sends"] == 2


def test_unconfirmed_after_the_quote_presents_nothing_and_asks_its_owed_link_once(door):
    door.status.append(answer(200, {"txid": TXID, "state": "unconfirmed",
                                    "present_again": True, "owed_url": f"/owed/lost{TXID}"}))
    door.owed.append(answer(200, {"settled": True, "refund": RECEIPT}))
    door.paid.extend([requests.ConnectionError("lost")] * 4)

    def late(record, path):
        record["expires_at"] = door.now[0] - 1
        return payment_status.settle(record, path)

    import lib.payment as module
    module._ask_door_orig = module._ask_door
    try:
        module._ask_door = late
        with pytest.raises(payment.PaymentError):
            payment.paid_request("POST", URL, body='{"input": "hello"}')
    finally:
        module._ask_door = module._ask_door_orig
        del module._ask_door_orig
    assert len(door.payments_presented()) == 4 and len(door.asked()) == 1
    assert len(door.asked(f"{SERVER}/owed/lost{TXID}")) == 1
    assert len(door.imports) == 1 and _closed(door)[0]["state"] == "refunded"


def test_refunded_imports_the_receipt_and_closes(door):
    door.status.append(answer(200, {"txid": TXID, "state": "refunded", "refund": RECEIPT}))
    with pytest.raises(payment.PaymentError) as stop:
        _pay(door)
    assert len(door.imports) == 1
    assert door.imports[0]["outputs"][0]["paymentRemittance"]["senderIdentityKey"] == SERVER_KEY
    assert "your wallet took it in" in str(stop.value)
    assert _closed(door)[0]["state"] == "refunded" and len(door.actions) == 1


def test_a_refund_the_wallet_refuses_keeps_the_record_with_its_import_command(door, monkeypatch):
    original = requests.post

    def post(url, **kwargs):
        if url.endswith("/internalizeAction"):
            return FakeResponse(body={"accepted": False})
        return original(url, **kwargs)

    monkeypatch.setattr(requests, "post", post)
    door.status.append(answer(200, {"txid": TXID, "state": "refunded", "refund": RECEIPT}))
    with pytest.raises(payment.PaymentError) as stop:
        _pay(door)
    assert "import-refund" in str(stop.value)
    (record,) = _open(door)
    assert "response" in record and _closed(door) == []
    assert payment.earlier_answer(record, door.now[0], lambda: "x") == (payment.IGNORE,
                                                                        "saved-refund")


def _share(door, sats, **more):
    refund = dict(RECEIPT, satoshis=sats)
    door.status.append(answer(200, {"txid": TXID, "state": "refunded", "refund": refund, **more}))
    with pytest.raises(payment.PaymentError) as stop:
        _pay(door)
    return str(stop.value)


@pytest.mark.parametrize("sats,which", [
    (5, "the refund is the whole payment"), (3, "the refund is 2 sats less than the payment"),
    (9, "the refund is 4 sats more than the payment")])
def test_a_refund_of_no_known_share_is_compared_with_what_the_record_says_was_paid(
        door, sats, which):
    said = _share(door, sats, refund_share="not_known", detail="the door's words")
    assert f"paid a refund of {sats} sats" in said and "your wallet took it in" in said
    assert "could not say whether that is the whole payment" in said
    assert f"This record says 5 sats were paid, so {which}." in said
    assert said.index(which) < said.index("`pay` will make a new payment")   # what to do, last
    assert len(door.imports) == 1 and _open(door) == []
    assert _closed(door)[0]["state"] == "refunded"


def test_a_refund_of_no_known_share_on_a_record_with_no_amount_says_it_cannot_tell(door):
    door.status.append(answer(200, {"txid": TXID, "state": "refunded", "refund": RECEIPT,
                                    "refund_share": "not_known"}))
    settle = payment_status.settle

    def no_amount(record, path):
        del record["satoshis"]
        return settle(record, path)
    payment_status.settle = no_amount
    try:
        with pytest.raises(payment.PaymentError) as stop:
            _pay(door)
    finally:
        payment_status.settle = settle
    assert "does not say how much was paid" in str(stop.value)


def test_a_refund_of_no_known_share_the_wallet_refuses_waits_with_both_said(door, monkeypatch):
    from test_payment_status_fold import _refusing_wallet
    _refusing_wallet(monkeypatch)
    said = _share(door, 3, refund_share="not_known")
    assert "import-refund" in said and "2 sats less than the payment" in said
    assert _open(door)[0]["response"] and _closed(door) == []


def test_a_refund_with_no_share_named_says_nothing_of_a_share(door):
    said = _share(door, 3)
    assert "whole payment" not in said and "less than the payment" not in said


def test_a_share_in_a_form_not_read_stops_with_the_record_open(door):
    said = _share(door, 3, refund_share="half")
    assert "does not read" in said and door.imports == [] and len(_open(door)) == 1


def test_an_excess_that_came_back_beside_served_not_kept_is_taken_in_and_said(door):
    """A payment charged on usage: served, no copy kept, the receipt under `refund`."""
    door.status.append(answer(200, {"txid": TXID, "state": "served", "answer_kept": False,
                                    "detail": "charged on usage", "refund": RECEIPT}))
    with pytest.raises(payment.PaymentError) as stop:
        _pay(door)
    said = str(stop.value)
    assert "took in a refund of 3 sats" in said and "keeps no copy" in said
    assert "--pay-again" in said and len(door.imports) == 1 and len(door.actions) == 1
    assert _open(door) == [] and _closed(door)[0]["state"] == "served-not-kept"


def test_refunded_with_no_receipt_kept_closes_and_imports_nothing(door):
    door.status.append(answer(200, {"txid": TXID, "state": "refunded", "receipt_kept": False}))
    with pytest.raises(payment.PaymentError) as stop:
        _pay(door)
    assert "no longer keeps the receipt" in str(stop.value)
    assert door.imports == [] and _closed(door)[0]["state"] == "refunded"


@pytest.mark.parametrize("owed", [
    {"txid": TXID, "state": "owed", "retryable": True, "owed_url": "/owed/paid" + TXID},
    {"txid": TXID, "state": "owed", "retryable": True, "refund_pending": True},
    {"txid": TXID, "state": "unavailable", "retryable": True, "description": "ask again"},
])
def test_owed_and_unavailable_ask_again_after_retry_after(door, owed):
    door.status.extend([answer(503, owed, headers={"Retry-After": "10"}), answer(200, SERVED)])
    result = _pay(door)
    assert json.loads(result.text) == KEPT and 10 in door.sleeps and len(door.asked()) == 2


def test_not_credited_closes_and_a_fresh_payment_may_be_sent(door):
    door.status.append(answer(200, {"txid": TXID, "state": "not_credited",
                                    "detail": "the wallet did not credit this payment; "
                                              "nothing was taken"}))
    with pytest.raises(payment.PaymentError) as stop:
        _pay(door)
    assert "did not credit" in str(stop.value) and "`pay` will make a new payment" in str(stop.value)
    assert len(door.actions) == 1 and _closed(door)[0]["state"] == "not-credited"
    # The helper itself paid nothing more; the next `pay` is the buyer's new purchase.
    assert [r for r in _open(door)] == []


def test_not_known_is_asked_each_minute_then_it_is_the_operator_s(door):
    door.status.extend([answer(404, NOT_KNOWN)] * 30)
    with pytest.raises(payment.PaymentError) as stop:
        _pay(door)
    assert len(door.asked()) == 10 and door.sleeps.count(60) == 9
    assert "does not know" in str(stop.value) and "retry-payment" in str(stop.value)
    assert "operator" in str(stop.value) and TXID in str(stop.value)
    assert len(door.actions) == 1 and len(_open(door)) == 1


def test_not_known_then_served(door):
    door.status.extend([answer(404, NOT_KNOWN), answer(200, SERVED)])
    assert json.loads(_pay(door).text) == KEPT and door.sleeps.count(60) == 1


def test_a_404_without_a_state_reads_the_manifest_again_and_does_what_1_1_8_does(door):
    door.status.append(answer(404, {"status": "error", "code": "NOT_FOUND",
                                    "description": "no such route"}))
    with pytest.raises(payment.PaymentError) as stop:
        _pay(door)
    assert door.manifest_reads == 2 and len(door.asked()) == 1
    assert "operator" in str(stop.value) and len(door.actions) == 1
    assert _open(door)[0]["state"] == "replayed-unconfirmed"


def test_retry_payment_after_the_quote_asks_the_door(door):
    door.status.extend([answer(503, {"txid": TXID, "state": "owed", "retryable": True},
                               headers={"Retry-After": "600"})] * 30)
    with pytest.raises(payment.PaymentError) as stop:
        _pay(door)
    assert "retry-payment" in str(stop.value)
    (record,) = _open(door)
    path = payment.PENDING_DIR / f"{TXID}.json"
    door.now[0] = record["expires_at"] + 3600
    door.status[:] = [answer(200, SERVED)]
    result = payment.retry_payment(path)
    assert json.loads(result.text) == KEPT and len(door.actions) == 1
    assert len(door.payments_presented()) == 1           # nothing presented after the quote


def test_another_wallet_identity_asks_nothing(door, use_wallet):
    door.paid.extend(TRIGGERS["409"])
    door.status.append(answer(200, SERVED))
    original = payment_status.status_route

    def switch(record):
        use_wallet("http://localhost:3322")              # another identity from here on
        return original(record)

    payment_status.status_route = switch
    try:
        with pytest.raises(payment.PaymentError):
            payment.paid_request("POST", URL, body='{"input": "hello"}')
    finally:
        payment_status.status_route = original
    assert door.asked() == []


def test_a_refund_beside_a_job_is_imported_and_the_job_is_not_read(door):
    door.status.append(answer(200, dict(JOB, refund=RECEIPT)))
    result = _pay(door)
    assert len(door.imports) == 1 and result.refund_result["accepted"] is True
    assert json.loads(result.text) == {"state": "job", "job_id": "job1", "poll_url": POLL}
    assert [r for r in door.requests if "/status/" in r[1]] == [] and _open(door) == []


def test_a_refund_beside_a_job_the_wallet_refuses_keeps_the_record_with_its_command(
        door, monkeypatch):
    original = requests.post

    def post(url, **kwargs):
        if url.endswith("/internalizeAction"):
            return FakeResponse(body={"accepted": False})
        return original(url, **kwargs)

    monkeypatch.setattr(requests, "post", post)
    door.status.append(answer(200, dict(JOB, refund=RECEIPT)))
    result = _pay(door)
    assert result.refund_result["accepted"] is False
    assert "import-refund" in result.refund_result["command"]
    (record,) = _open(door)
    assert "response" in record and _closed(door) == []


def test_the_same_refund_in_the_kept_answer_and_beside_it_is_imported_once(door):
    kept = {"status": 200, "body": dict(KEPT, refund=RECEIPT)}
    door.status.append(answer(200, dict(SERVED, answer=kept, refund=RECEIPT)))
    result = _pay(door)
    assert len(door.imports) == 1 and result.refund_result["accepted"] is True
    assert _open(door) == [] and len(_closed(door)) == 1


def test_two_refunds_in_the_kept_answer_and_beside_it_are_each_imported(door):
    other = dict(RECEIPT, txid="ef" * 32)
    kept = {"status": 200, "body": dict(KEPT, refund=other)}
    door.status.append(answer(200, dict(SERVED, answer=kept, refund=RECEIPT)))
    _pay(door)
    assert len(door.imports) == 2


# A record a first run left open: the bounds ran out, or the run stopped (1.1.8's stop
# at a door that did not yet name the route).  A later `pay` asks the door first.
def _left_open(door, how):
    if how == "bounds ran out":
        door.status.extend([answer(503, {"txid": TXID, "state": "owed", "retryable": True},
                                   headers={"Retry-After": "600"})] * 30)
    else:
        door.manifest = None
    with pytest.raises(payment.PaymentError):
        _pay(door)
    (record,) = _open(door)
    door.now[0] = record["expires_at"] + 3600
    door.status[:] = []
    door.manifest = {"capabilities": {"paymentStatus": "/payments/{txid}"}}
    return len(door.asked()), len([r for r in door.requests if r[1] == URL])


def _pay_later(door):
    return payment.paid_request("POST", URL, body='{"input": "hello"}')


@pytest.mark.parametrize("how", ["bounds ran out", "first run stopped"])
def test_a_record_left_open_is_asked_about_again_by_a_later_pay(door, how):
    asked, sends = _left_open(door, how)
    door.status.append(answer(200, SERVED))
    result = _pay_later(door)
    assert json.loads(result.text) == KEPT and len(door.asked()) == asked + 1
    assert len([r for r in door.requests if r[1] == URL]) == sends     # no quote, no send
    assert len(door.actions) == 1 and _open(door) == []
    assert _closed(door)[0]["state"] == "delivered"


@pytest.mark.parametrize("how", ["bounds ran out", "first run stopped"])
def test_a_later_pay_says_the_operator_only_after_minutes_of_not_known(door, how):
    asked, sends = _left_open(door, how)
    door.status.extend([answer(404, NOT_KNOWN)] * 30)
    with pytest.raises(payment.PaymentError) as stop:
        _pay_later(door)
    assert len(door.asked()) == asked + 10 and "does not know" in str(stop.value)
    assert "operator" in str(stop.value) and "retry-payment" in str(stop.value)
    assert len([r for r in door.requests if r[1] == URL]) == sends     # no quote, no send
    assert len(door.actions) == 1 and len(_open(door)) == 1


def test_a_later_pay_at_a_door_with_no_route_says_the_operator_without_asking(door):
    asked, _ = _left_open(door, "bounds ran out")
    door.manifest = None
    with pytest.raises(payment.PaymentError) as stop:
        _pay_later(door)
    assert "An earlier record for this request is not settled" in str(stop.value)
    assert len(door.asked()) == asked and len(door.actions) == 1


def test_a_later_pay_whose_bounds_run_out_again_names_retry_payment_not_the_operator(door):
    asked, _ = _left_open(door, "bounds ran out")
    door.status.extend([answer(503, {"txid": TXID, "state": "owed", "retryable": True})] * 30)
    with pytest.raises(payment.PaymentError) as stop:
        _pay_later(door)
    text = str(stop.value)
    assert "retry-payment" in text and "never makes a new payment" in text
    assert "An earlier record" not in text
    assert len(door.asked()) == asked + payment_status.BOUNDS.questions
    assert len(door.actions) == 1 and len(_open(door)) == 1


def test_a_later_pay_on_purpose_asks_nothing(door):
    asked, _ = _left_open(door, "bounds ran out")
    door.paid.append(answer(200, {"ok": True}))       # this fake quotes once: a free answer
    result = payment.paid_request("POST", URL, body='{"input": "hello"}', pay_again=True)
    assert json.loads(result.text) == {"ok": True} and len(door.asked()) == asked


@pytest.mark.parametrize("how", ["bounds ran out", "first run stopped"])
def test_retry_payment_on_a_record_left_open_asks_the_door_again(door, how):
    asked, sends = _left_open(door, how)
    door.status.append(answer(200, SERVED))
    result = payment.retry_payment(payment.PENDING_DIR / f"{TXID}.json")
    assert json.loads(result.text) == KEPT and len(door.asked()) == asked + 1
    assert len([r for r in door.requests if r[1] == URL]) == sends and len(door.actions) == 1


# --- 3. What a door should never answer ----------------------------------------------------

def _stops_open(door, *answers, polls=()):
    door.status.extend(answers)
    door.polls.extend(polls)
    with pytest.raises(payment.PaymentError) as stop:
        _pay(door)
    assert len(door.actions) == 1 and door.imports == []
    assert len(_open(door)) == 1 and _closed(door) == []
    return str(stop.value)


def test_a_state_the_helper_does_not_know_stops_at_once(door):
    text = _stops_open(door, answer(200, {"txid": TXID, "state": "paid_twice_maybe"}))
    assert "does not read" in text and "retry-payment" in text and len(door.asked()) == 1


def test_served_with_no_answer_and_no_answer_kept_stops(door):
    _stops_open(door, answer(200, {"txid": TXID, "state": "served", "kept_at": 1}))
    assert len(door.asked()) == 1


@pytest.mark.parametrize("refund", [
    {"error": "refund failed", "retryable": True},
    dict(RECEIPT, satoshis=0), dict(RECEIPT, txid="zz"), dict(RECEIPT, transaction="%%%"),
    {k: v for k, v in RECEIPT.items() if k != "senderIdentityKey"}, "the receipt",
])
def test_refunded_with_a_refund_that_is_not_a_receipt_imports_nothing(door, refund):
    _stops_open(door, answer(200, {"txid": TXID, "state": "refunded", "refund": refund}))


@pytest.mark.parametrize("link", ["https://elsewhere.example/status/job1", "//elsewhere.example/x",
                                  "http://service.example.test/status/job1",
                                  "https://service.example.test:8443/status/job1",
                                  "/status/../payments/x", "/status/\\job", "status/job1", None,
                                  "/status/job1 x"])
def test_a_poll_link_to_another_host_or_form_is_never_followed(door, link):
    _stops_open(door, answer(200, {"txid": TXID, "state": "job", "job_id": "j",
                                   "poll_url": link}))
    assert [r for r in door.requests if r[1] not in (URL, ROUTE)] == []


def test_a_retry_after_of_a_year_waits_the_bound_and_stops_inside_the_total(door):
    year = str(365 * 24 * 3600)
    text = _stops_open(door, *[answer(503, {"txid": TXID, "state": "owed", "retryable": True},
                                      headers={"Retry-After": year})] * 50)
    asked_sleeps = [s for s in door.sleeps if s not in payment.PAYMENT_BACKOFF]
    assert max(asked_sleeps) == payment_status.BOUNDS.longest_wait
    assert sum(asked_sleeps) < payment_status.BOUNDS.seconds
    assert "retry-payment" in text


def test_an_endless_owed_stops_inside_both_bounds_with_the_record_open(door):
    text = _stops_open(door, *[answer(503, {"txid": TXID, "state": "owed", "retryable": True},
                                      headers={"Retry-After": "1"})] * 100)
    assert len(door.asked()) == payment_status.BOUNDS.questions
    assert "asked service.example.test what happened to it 20 times" in text
    assert "retry-payment" in text and "never makes a new payment" in text


def test_an_unsigned_not_known_is_no_answer(door):
    """Unsigned words say nothing: no 60-second wait, no conclusion, asked again
    within the bounds, the record kept open."""
    _stops_open(door, *[answer(404, NOT_KNOWN, signed=False)] * 30)
    assert 60 not in door.sleeps and len(door.asked()) == payment_status.BOUNDS.questions


def test_an_answer_signed_by_another_key_is_no_answer(door):
    door.status.extend([answer(200, SERVED, headers={"identity": KEY_A})] * 30)
    _stops_open(door)


def test_an_answer_about_another_txid_is_not_read(door):
    _stops_open(door, answer(200, dict(SERVED, txid="ef" * 32)))


# --- 4. The rules no path breaks -----------------------------------------------------------

@pytest.mark.parametrize("then", ["pay", "retry-payment", "pay after the quote"])
def test_not_known_never_leads_to_a_new_payment_by_any_path(door, then):
    door.status.extend([answer(404, NOT_KNOWN)] * 40)
    with pytest.raises(payment.PaymentError):
        _pay(door)
    if then == "pay after the quote":
        door.now[0] += 3600
    with pytest.raises(payment.PaymentError):
        if then == "retry-payment":
            payment.retry_payment(payment.PENDING_DIR / f"{TXID}.json")
        else:
            payment.paid_request("POST", URL, body='{"input": "hello"}')
    assert len(door.actions) == 1


def test_no_function_here_reaches_create_action():
    source = Path(payment_status.__file__).read_text()
    assert "create_action" not in source and "createAction" not in source.replace(
        "Nothing here calls createAction", "")
    assert "create_payment" not in source


def test_every_wait_goes_through_the_one_budget():
    source = Path(payment_status.__file__).read_text()
    assert source.count("time.sleep(") == 1                # _Budget.wait
    assert source.count("BOUNDS = Bounds(") == 1


@pytest.mark.parametrize("link,url", [
    ("/status/job1", SERVER + "/status/job1"),
    ("/owed/lost" + TXID, SERVER + "/owed/lost" + TXID),
    (SERVER + "/status/a?b=1", SERVER + "/status/a?b=1"),
    ("HTTPS://SERVICE.EXAMPLE.TEST/status/a", SERVER + "/status/a"),
    ("https://service.example.test.evil/x", None), ("https://user@service.example.test/x", None),
    ("javascript:alert(1)", None), ("/a#frag", None), ("", None), (7, None),
    ("/a\n/b", None), ("/" + "a" * 3000, None),
])
def test_door_link_is_the_one_check(link, url):
    assert payment_status.door_link({"server": SERVER}, link) == url


def test_the_readme_table_is_this_table():
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text()
    for row in payment_status.STATUS_ANSWERS:
        assert "| " + " | ".join(row) + " |" in readme, row[0]
