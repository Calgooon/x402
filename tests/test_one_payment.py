"""One payment per request: the wallet's createAction is called at most once.

The permanent form of the 2026-12-08 stub-wallet count. For every answer a
door can give to a presented payment, in header and in multipart mode, given
once (then a signed 200) or on every send, exactly one createAction is made.
Then the lost-wallet-answer cases, the answer table against the README, and
the multipart signing switch against a local door that reads both forms.
No real wallet or network is touched.
"""
from __future__ import annotations
import base64
import hashlib
import json
import re
from email.utils import formatdate
from pathlib import Path
from urllib.parse import urlparse

import pytest
import requests

from conftest import FakeResponse
from lib import auth_request, metanet, payment
from lib.headers import filter_signable_headers
from lib.serialize import serialize_request
from test_payment_retry import SENDS, TXID, URL, server  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parents[1]
BAD_SIGNATURE = {"x-bsv-auth-signature": "00"}
ELSEWHERE = {"Location": "https://elsewhere.example.test/paid"}


def _after(seconds, answer):
    """An answer that arrives only after ``seconds`` on the clock, INSIDE the send."""
    def outcome(now):
        now[0] += seconds
        return answer
    return outcome

# (name, outcome) where outcome is what the door answers to a paid send:
# an exception, or (status, body, signed[, extra headers]).
OUTCOMES = [
    ("connection error", requests.ConnectionError("refused")),
    ("read timeout", requests.Timeout("read timed out")),
    ("unsigned 502", (502, None, False)),
    ("unsigned 503", (503, None, False)),
    ("unsigned 504", (504, None, False)),
    ("unsigned 401", (401, {"code": "ERR_AUTH"}, False)),
    ("200 bad signature", (200, {"ok": True}, False, BAD_SIGNATURE)),
    ("signed 503 retryable", (503, {"code": "ERR_PAYMENT_UNAVAILABLE", "retryable": True}, True, {"Retry-After": "1"})),
    ("signed 503 unavailable, reference form", (503, {"status": "error", "code": "ERR_PAYMENT_UNAVAILABLE"}, True)),
    ("signed 503 header service", (503, {"code": "ERR_HEADER_SERVICE_UNAVAILABLE"}, True)),
    ("signed 503 other", (503, {"code": "OTHER"}, True)),
    ("signed 202", (202, {"status": "pending"}, True, {"Retry-After": "1"})),
    ("signed 400 ERR_PAYMENT_INVALID", (400, {"code": "ERR_PAYMENT_INVALID"}, True)),
    ("signed 400 ERR_INVALID_PAYMENT", (400, {"status": "error", "code": "ERR_INVALID_PAYMENT"}, True)),
    ("signed 400 ERR_INVALID_DERIVATION_PREFIX", (400, {"status": "error", "code": "ERR_INVALID_DERIVATION_PREFIX"}, True)),
    ("signed 400 ERR_MALFORMED_PAYMENT", (400, {"status": "error", "code": "ERR_MALFORMED_PAYMENT"}, True)),
    ("signed 400 ERR_PAYMENT_FAILED", (400, {"status": "error", "code": "ERR_PAYMENT_FAILED"}, True)),
    ("signed 413", (413, {"status": "error", "code": "ERR_MALFORMED_PAYMENT"}, True)),
    ("signed 422 work bound", (422, {"status": "error", "code": "ERR_PAYMENT_UNJUDGED", "description": "work bound"}, True)),
    ("signed 507", (507, {"status": "error", "code": "ERR_PAYMENT_SIZE"}, True)),
    ("unsigned 413 from a proxy", (413, {"error": "too large"}, False)),
    ("signed 400 ERR_QUOTE_EXPIRED", (400, {"code": "ERR_QUOTE_EXPIRED"}, True)),
    ("signed 409 ERR_PAYMENT_REPLAYED", (409, {"code": "ERR_PAYMENT_REPLAYED"}, True)),
    ("signed 402 ERR_PAYMENT_NOT_CREDITED", (402, {"code": "ERR_PAYMENT_NOT_CREDITED"}, True)),
    ("fresh signed 402", (402, {"code": "ERR_PAYMENT_REQUIRED"}, True)),
    ("unsigned 402", (402, {"code": "ERR_PAYMENT_REQUIRED"}, False)),
    # The folds of the 1.1.5 review: 408, 429, retryable, redirects, Retry-After
    # as an HTTP date, and the clock advanced inside a send.
    ("unsigned 408", (408, None, False)),
    ("signed 408", (408, {"code": "ERR_REQUEST_TIMEOUT"}, True)),
    ("unsigned 429", (429, {"error": "slow down"}, False, {"Retry-After": "1"})),
    ("signed 429", (429, {"code": "ERR_RATE_LIMITED"}, True, {"Retry-After": "1"})),
    ("signed 400 retryable", (400, {"code": "OTHER", "retryable": True}, True)),
    ("signed 500 retryable", (500, {"code": "ERR_SERVER_MISCONFIGURED", "retryable": True}, True)),
    ("signed 503 Retry-After date", (503, {"code": "ERR_PAYMENT_UNAVAILABLE"}, True,
                                     {"Retry-After": formatdate(1004, usegmt=True)})),
    ("signed 307 redirect", (307, {"moved": True}, True, ELSEWHERE)),
    ("unsigned 302 redirect", (302, None, False, ELSEWHERE)),
    ("timeout at 900 s", _after(900, requests.ReadTimeout("slow job"))),
    ("connection drop at 299 s", _after(299, requests.ConnectionError("dropped"))),
    ("signed 400 at 400 s", _after(400, (400, {"code": "ERR_PAYMENT_INVALID", "description": "bad script"}, True))),
    ("signed 409 at 400 s", _after(400, (409, {"code": "ERR_PAYMENT_REPLAYED"}, True))),
    ("signed 200 at 600 s", _after(600, (200, {"ok": True}, True))),
]

STOPS = {  # outcome -> the state its record is kept in
    "signed 503 other": "terminal-unresolved",
    "signed 400 ERR_PAYMENT_INVALID": "terminal-unresolved",
    "signed 400 ERR_INVALID_PAYMENT": "terminal-unresolved",
    "signed 400 ERR_INVALID_DERIVATION_PREFIX": "terminal-unresolved",
    "signed 400 ERR_MALFORMED_PAYMENT": "terminal-unresolved",
    "signed 400 ERR_PAYMENT_FAILED": "terminal-unresolved",
    "signed 413": "terminal-unresolved",
    "signed 422 work bound": "terminal-unresolved",
    "signed 507": "terminal-unresolved",
    "unsigned 413 from a proxy": "presenting",
    "signed 400 ERR_QUOTE_EXPIRED": "expired-unclaimed",
    "signed 409 ERR_PAYMENT_REPLAYED": "replayed-unconfirmed",
    "signed 402 ERR_PAYMENT_NOT_CREDITED": "presenting",
    "fresh signed 402": "presenting",
    "unsigned 402": "presenting",
    "signed 307 redirect": "presenting",
    "unsigned 302 redirect": "presenting",
    "signed 400 at 400 s": "terminal-unresolved",
    "signed 409 at 400 s": "replayed-unconfirmed",
    # 1.1.8: `retryable` is read on a 503 only; on a 400 or a 500 the answer stops.
    "signed 400 retryable": "terminal-unresolved",
    "signed 500 retryable": "terminal-unresolved",
}
DELIVERED_FIRST = {"signed 200 at 600 s"}


def _run(server, monkeypatch, outcome, mode, persistent):
    outcomes, actions, calls, _, _, _ = server
    if mode == "multipart":
        monkeypatch.setattr(payment, "MULTIPART_THRESHOLD", 1)
    outcomes.extend([outcome] * 400 if persistent else [outcome] + [(200, {"ok": True}, True)] * 40)
    try:
        result = payment.paid_request("POST", URL, body='{"input": "hello"}')
    except payment.PaymentError as exc:
        result = exc
    for headers, data, _ in calls[1:]:
        if mode == "multipart":
            assert headers["content-type"].startswith("multipart/form-data; boundary=")
            assert "x-bsv-payment" not in headers and b'name="x-bsv-payment"' in data
        else:
            assert "x-bsv-payment" in headers
    # A paid send never follows a redirect.
    assert all(options.get("allow_redirects") is False for options in SENDS[1:])
    return result, actions, calls


@pytest.mark.parametrize("mode", ["header", "multipart"])
@pytest.mark.parametrize("persistent", [True, False], ids=["persistent", "once-then-200"])
@pytest.mark.parametrize("name, outcome", OUTCOMES, ids=[o[0] for o in OUTCOMES])
def test_exactly_one_create_action(server, monkeypatch, name, outcome, mode, persistent):
    result, actions, calls = _run(server, monkeypatch, outcome, mode, persistent)
    assert len(actions) == 1, f"{name}: {len(actions)} createAction calls"
    # Every paid send carries the same payment.
    frames = {(h.get("x-bsv-payment"), d if mode == "header" else d.split(b"\r\n", 1)[1]) for h, d, _ in calls[1:]}
    assert len(frames) == 1
    record = payment.PENDING_DIR / f"{TXID}.json"
    closed = payment.PENDING_DIR.parent / "closed" / f"{TXID}.json"
    if name in STOPS or (name == "unsigned 401" and persistent):
        # A stop keeps the record, never deletes it, and names the txid.
        assert record.exists() and json.loads(record.read_text())["state"] == STOPS.get(name, "presenting")
        assert TXID in str(getattr(result, "payment_state", {}).get("txid", result))
        if name == "signed 422 work bound":
            assert "ERR_PAYMENT_UNJUDGED" in result.payment_state["message"]
            assert "work bound" in result.payment_state["message"]
        if name == "signed 400 at 400 s":
            # A door's own late answer reaches the caller as the door's answer.
            assert "ERR_PAYMENT_INVALID" in result.payment_state["message"]
            assert "bad script" in result.payment_state["message"]
            assert "quote expired" not in result.payment_state["message"]
        if "redirect" in name:
            assert "elsewhere.example.test" in str(result)
            assert all("elsewhere" not in str(c[0]) for c in calls)
    elif not persistent or name in DELIVERED_FIRST:
        assert getattr(result, "status_code", None) == 200
        assert closed.exists() and not record.exists()
        assert json.loads(closed.read_text())["state"] == "delivered"
    else:
        # Budget exhausted on the same payment: kept for retry-payment.
        assert isinstance(result, payment.PaymentError) and record.exists()


def _lost_wallet(server, monkeypatch, listed, answered=False):
    """The wallet makes (or refuses) the payment, and its answer never arrives."""
    _, actions, calls, _, _, _ = server
    lists = []
    real_post = requests.post

    def post(url, **kwargs):
        if url.endswith("/createAction"):
            actions.append(kwargs["json"])
            if answered:
                return FakeResponse(400, {"error": "Insufficient funds"})
            raise requests.ReadTimeout("wallet answer lost")
        if url.endswith("/listActions"):
            lists.append(kwargs["json"])
            if listed is None:
                raise requests.ConnectionError("wallet gone")
            script = actions[0]["outputs"][0]["lockingScript"]
            older = [{"txid": "cd" * 32, "status": "completed", "outputs": [{"lockingScript": "76a914" + "00" * 20 + "88ac"}]}]
            found = [dict(a, outputs=[{"lockingScript": script}]) for a in listed]
            asked = kwargs["json"]
            rows = [*older * (120 - len(found)), *found]
            return FakeResponse(body={"totalActions": 120, "actions": rows[
                asked.get("offset", 0):][:asked["limit"]]})
        return real_post(url, **kwargs)

    monkeypatch.setattr(requests, "post", post)
    with pytest.raises(payment.PaymentError) as exc:
        payment.paid_request("POST", URL, body='{"input": "hello"}')
    return exc.value, actions, calls, lists


@pytest.mark.parametrize("listed", [None, [], [{"txid": "ab" * 32, "status": "completed", "satoshis": 5}]],
                         ids=["wallet-unreachable", "wallet-has-none", "wallet-made-it"])
def test_lost_wallet_answer_never_pays_again(server, monkeypatch, listed):
    error, actions, calls, lists = _lost_wallet(server, monkeypatch, listed)
    assert len(actions) == 1 and len(calls) == 1      # one createAction, nothing presented
    [path] = list(payment.PENDING_DIR.glob("*.json"))
    record = json.loads(path.read_text())
    # No label on the action (MetaNet Client asks permission per new label);
    # the wallet is asked without a label filter, over its newest actions.
    assert "labels" not in actions[0]
    if listed is not None:
        assert lists[0] == {"labels": [], "limit": 1}
        assert lists[1]["labels"] == [] and lists[1]["offset"] == 120 - payment.WALLET_LOOKBACK
        assert lists[1]["includeOutputLockingScripts"] is True
    assert record["locking_script"] == actions[0]["outputs"][0]["lockingScript"]
    assert record["state"] == "wallet-answer-lost"
    # What was asked was written before the wallet was called, and survives.
    for key in ("derivationPrefix", "derivationSuffix", "satoshis", "server", "request_id", "locking_script"):
        assert record[key]
    assert str(path) in str(error)
    # Found sent and not presented: pay stops (retry-payment can still present it in
    # the quote's last seconds); found nothing: pay and retry-payment take it up again.
    assert ("Do not pay again" in str(error) if listed
            else "never make a new payment" in str(error))
    if listed:
        assert record["txid"] == "ab" * 32 and record["wallet_status"] == "completed"
        assert ("ab" * 32) in str(error)
    elif listed is None:
        assert "could not be asked" in str(error)
    # The hand command only asks the wallet again; it never pays.  A payment the
    # wallet showed is presented only inside its quote (no source here gave its
    # transaction, so it was not delivered: one plain sentence).
    with pytest.raises(payment.PaymentError,
                       match="did not present it" if listed else "presented nothing"):
        payment.retry_payment(path)
    assert len(actions) == 1 and len(calls) == 1


def test_wallet_refusal_it_confirms_closes_the_record(server, monkeypatch):
    error, actions, calls, lists = _lost_wallet(server, monkeypatch, [], answered=True)
    # The count, then the whole list of 120, a page at a time (a refusal is read deep).
    assert len(actions) == 1 and len(calls) == 1
    assert [(asked["offset"], asked["limit"]) for asked in lists[1:]] == [(70, 50), (21, 50), (0, 22)]
    assert "answered that it refused to make the payment" in str(error)
    assert list(payment.PENDING_DIR.glob("*.json")) == []
    [closed] = list((payment.PENDING_DIR.parent / "closed").glob("*.json"))
    assert json.loads(closed.read_text())["state"] == "wallet-refused"


def test_record_is_written_before_the_wallet_is_called(server, monkeypatch):
    seen = []
    real = payment.create_action

    def create_action(**kwargs):
        seen.append([json.loads(p.read_text())["state"] for p in payment.PENDING_DIR.glob("*.json")])
        return real(**kwargs)

    monkeypatch.setattr(payment, "create_action", create_action)
    server[0].append((200, {"ok": True}, True))
    payment.paid_request("POST", URL)
    assert seen == [["creating"]]


def test_closed_records_are_pruned_after_thirty_days(server):
    server[0].append((200, {"ok": True}, True))
    payment.paid_request("POST", URL)
    closed = payment.PENDING_DIR.parent / "closed" / f"{TXID}.json"
    closed_at = json.loads(closed.read_text())["closed_at"]
    assert payment.prune_closed(closed_at + 29 * 86400) == 0 and closed.exists()
    assert payment.prune_closed(closed_at + 31 * 86400) == 1 and not closed.exists()


def test_readme_table_is_the_code_table():
    readme = (ROOT / "README.md").read_text()
    for when, does, record in payment.PAID_ANSWERS:
        assert f"| {when} | {does} | {record} |" in readme, when


# --- Multipart: today's signing form and the reference's, against a door that reads both ---

def _door_reading_both(monkeypatch, accepts=("media-type", "whole")):
    """A local door that rebuilds the signed request both ways and says which matched."""
    monkeypatch.setattr(auth_request, "create_signature",
                        lambda data, **kw: hashlib.sha256(data).digest())
    seen = []

    def request(method, url, headers, data, timeout, **options):
        parsed = urlparse(url)
        signed = bytes.fromhex(headers["x-bsv-auth-signature"])
        form = None
        for candidate, whole in (("media-type", False), ("whole", True)):
            signable = filter_signable_headers(
                {k: v for k, v in headers.items() if not k.startswith("x-bsv-auth-")}, whole_multipart=whole)
            payload = serialize_request(base64.b64decode(headers["x-bsv-auth-request-id"]), method,
                                        parsed.path or None, None, signable, data)
            if hashlib.sha256(payload).digest() == signed and candidate in accepts:
                form = form or candidate
        seen.append((headers.get("content-type"), form))
        return FakeResponse(200 if form else 401, {"form": form})

    monkeypatch.setattr(requests, "request", request)
    return seen


@pytest.mark.parametrize("switch, expected", [(None, "media-type"), ("1", "whole")])
def test_multipart_signing_switch(net, monkeypatch, switch, expected):
    if switch is None:
        monkeypatch.delenv("X402_SIGN_MULTIPART_BOUNDARY", raising=False)
    else:
        monkeypatch.setenv("X402_SIGN_MULTIPART_BOUNDARY", switch)
    seen = _door_reading_both(monkeypatch)
    body, content_type = payment.build_multipart_body('{"derivationPrefix":"p"}', b'{"a":1}', "application/json")
    response = auth_request.authenticated_request("POST", "https://door.example.test/paid",
                                                  headers={"content-type": content_type}, body=body)
    assert response.status_code == 200
    assert seen == [(content_type, expected)]
    # A non-multipart content type is signed as its media type under both settings.
    seen.clear()
    auth_request.authenticated_request("POST", "https://door.example.test/paid",
                                       headers={"content-type": "application/json; charset=utf-8"}, body=b"{}")
    assert seen[0][1] == "media-type"


def test_switch_is_off_by_default_because_todays_doors_read_one_form(net, monkeypatch):
    monkeypatch.delenv("X402_SIGN_MULTIPART_BOUNDARY", raising=False)
    from lib.headers import sign_whole_multipart_content_type
    assert sign_whole_multipart_content_type() is False
    monkeypatch.setenv("X402_SIGN_MULTIPART_BOUNDARY", "1")
    seen = _door_reading_both(monkeypatch, accepts=("media-type",))  # a door of today
    body, content_type = payment.build_multipart_body('{"derivationPrefix":"p"}')
    response = auth_request.authenticated_request("POST", "https://door.example.test/paid",
                                                  headers={"content-type": content_type}, body=body)
    assert response.status_code == 401 and seen[0][1] is None


def test_paid_multipart_record_keeps_its_signing_form(server, monkeypatch):
    monkeypatch.setenv("X402_SIGN_MULTIPART_BOUNDARY", "1")
    monkeypatch.setattr(payment, "MULTIPART_THRESHOLD", 1)
    outcomes = server[0]
    outcomes.extend([requests.ConnectionError("lost"), (200, {"ok": True}, True)])
    payment.paid_request("POST", URL, body="{}")
    closed = payment.PENDING_DIR.parent / "closed" / f"{TXID}.json"
    assert json.loads(closed.read_text())["sign_whole_multipart_content_type"] is True


# --- Issues #1, #7, #8 ---

def test_issue_1_skill_says_agents_advertise_multipart():
    skill = (ROOT / "skills/x402/SKILL.md").read_text()
    notes = (ROOT / "skills/x402/lib/CLAUDE.md").read_text()
    assert "No live x402agency.com agent currently advertises multipart" not in skill + notes
    assert "advertises `x-bsv-payment-transports: header,multipart`" in skill


def test_issue_7_timed_out_paid_send_never_pays_again(server, monkeypatch):
    outcomes, actions, calls, _, _, _ = server
    outcomes.extend([requests.ReadTimeout("slow job")] * 10)
    with pytest.raises(payment.PaymentError) as exc:
        payment.paid_request("POST", URL)
    assert len(actions) == 1
    assert all(timeout == 900 for _, _, timeout in calls[1:])
    assert TXID in str(exc.value) and "retry-payment" in str(exc.value)


def test_issue_8_auth_poll_imports_a_served_refund(net, monkeypatch):
    from lib import refund as refund_mod
    imported = []
    monkeypatch.setattr(refund_mod, "process_refund",
                        lambda r: imported.append(r.txid) or {"accepted": True})
    body = {"status": "failed", "refund": {
        "transaction": "AQID", "derivationPrefix": "p", "derivationSuffix": "s",
        "senderIdentityKey": "02" + "11" * 32, "satoshis": 357346, "txid": "08" * 32}}
    signed = requests.Response()
    signed.status_code, signed._content, signed.signature_verdict = 200, json.dumps(body).encode(), "signed"
    assert refund_mod.import_served_refund(signed)["accepted"] is True and imported == ["08" * 32]
    signed.signature_verdict = "UNSIGNED"
    assert refund_mod.import_served_refund(signed) is None and len(imported) == 1
    helper = (ROOT / "skills/x402/scripts/brc31_helpers.py").read_text()
    auth_branch = helper[helper.index('elif cmd == "auth"'):helper.index('elif cmd == "import-refund"')]
    assert "import_served_refund" in auth_branch
