"""1.1.15: four statements say exactly what is known.

A WALLET THAT CANNOT TAKE A REQUEST FOR ITS SIZE: when the wallet answers HTTP 413 to the
request that signs, or to the one that checks a door's signature, the helper says that, what
was to be signed or checked and its size, and that this wallet could not verify the answer.
The verdict of such an answer is ``NOT VERIFIED``, and what follows is what follows any answer
with no verified signature.  Every other failure of those two calls keeps its words.

TWO RECORDS OF ONE REQUEST: a stop for one of them names that record's own links.

AN ACTION'S EARLIER REQUESTS: a record with no txid of its own holds only those the wallet
named for earlier requests, and every run says them so: one, "for an earlier request of this
action"; several, "your wallet's answers to earlier requests of this action have named".

The same faked door and wallet as tests/test_payment_status.py.  No socket is reached.
"""
from __future__ import annotations

import hashlib
import json

import pytest
import requests

from conftest import FakeResponse
from lib import auth_request, metanet, payment
from test_action_and_kept_copy import (ACTION, DROPPED, LATE, OTHER_TXID, REVIEW, SECOND,
                                       _execute, asked)  # noqa: F401  (the fixture)
from test_found_by_its_request import REQUEST
from test_paid_upload_unfinished import ENTRIES, _run
from test_payment_status import KEPT, TXID, answer, door  # noqa: F401  (the fixture)
from test_says_when_paid import _of_114
from test_served_and_given import PAY

# --- a wallet that cannot take a request for its size ---------------------------------------------

LIMIT = 2_000
FREE = "https://service.example.test/status/job1"      # an address that asks for no payment
LARGE = {"text": "x" * 5_000}
TOO_LARGE = FakeResponse(413, {"message": "payload too large"})
NOT_JSON = FakeResponse(413)
NOT_JSON.text = "Payload Too Large"
SIGNING = ("Your wallet could not take a request this large (it answered HTTP 413 to "
           "/createSignature): the request to sign is {} bytes as signed; this wallet could not "
           "sign it, and it was not sent.")
CHECKING = ("our wallet could not take a request this large (it answered HTTP 413 to "
            "/verifySignature): the answer to check, HTTP {}, is {} bytes as signed; this wallet "
            "could not verify it")


def _wallet(monkeypatch, sign=None, check=None, large=lambda data: len(data) > LIMIT):
    """The wallet the door's fixture fakes, asked over HTTP as the helper asks it.  ``sign``
    and ``check``: its answer to a request to sign, or to check, what is ``large`` (more
    than LIMIT bytes; an exception is raised); None: as for a small one.  The sizes it was
    asked about."""
    post, sizes = requests.post, {"createSignature": [], "verifySignature": []}

    def asked_of(url, **kwargs):
        call = url.rsplit("/", 1)[1]
        if call not in sizes:
            return post(url, **kwargs)
        size = len(kwargs["json"]["data"])
        sizes[call].append(size)
        outcome = ((sign if call == "createSignature" else check)
                   if large(bytes(kwargs["json"]["data"])) else None)
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome is not None:
            return outcome
        if call == "createSignature":
            return post(url, **kwargs)
        asked = kwargs["json"]
        return FakeResponse(body={"valid": hashlib.sha256(
            bytes(asked["data"])).digest() == bytes(asked["signature"])})
    monkeypatch.setattr(requests, "post", asked_of)
    monkeypatch.setattr(auth_request, "_call", metanet._call)
    return sizes


@ENTRIES
@pytest.mark.parametrize("command", ["auth", "pay"])
@pytest.mark.parametrize("refusal", [TOO_LARGE, NOT_JSON], ids=["in JSON", "in plain text"])
def test_a_request_too_large_for_the_wallet_to_sign_is_said_as_that(
        door, monkeypatch, capsys, entry, command, refusal):  # noqa: F811
    sizes = _wallet(monkeypatch, sign=refusal)
    code, out, said = _run(monkeypatch, capsys, entry, command, "POST", REQUEST[1],
                           json.dumps(LARGE))
    [size] = sizes["createSignature"]
    assert code == 1 and size > LIMIT and door.requests == [] and door.actions == []
    assert SIGNING.format(size) in said and "Failed to sign" not in said
    if entry == "helpers":
        assert out == {"error": "AuthRequestError", "message": SIGNING.format(size)}


@ENTRIES
@pytest.mark.parametrize("command", ["auth", "pay"])
@pytest.mark.parametrize("refusal", [TOO_LARGE, NOT_JSON], ids=["in JSON", "in plain text"])
def test_an_answer_too_large_for_the_wallet_to_check_is_not_called_a_bad_signature(
        door, monkeypatch, capsys, entry, command, refusal):  # noqa: F811
    """An answer to a request that needs no payment: given, with its verdict."""
    sizes = _wallet(monkeypatch, check=refusal)
    door.polls.append(answer(200, LARGE))
    code, out, said = _run(monkeypatch, capsys, entry, command, "GET", FREE)
    [size] = [size for size in sizes["verifySignature"] if size > LIMIT]
    assert code == 1 and door.actions == []
    assert "Response: 200 NOT VERIFIED" in said and "BAD SIGNATURE" not in said
    assert [line for line in said.splitlines() if line == "Y" + CHECKING.format(200, size) + "."]
    if entry == "helpers":
        assert out["verdict"] == "NOT VERIFIED" and json.loads(out["body"]) == LARGE


# What each other failure of the two calls says: the words of 1.1.14.
SIGN_FAILURES = {
    "HTTP 500": (FakeResponse(500, {"message": "boom"}),
                 'Failed to sign request: MetaNet Client /createSignature returned HTTP 500: '
                 '"boom"'),
    "HTTP 400": (FakeResponse(400, {"message": "no"}),
                 'Failed to sign request: MetaNet Client /createSignature returned HTTP 400: '
                 '"no"'),
    "HTTP 414": (FakeResponse(414, {"message": "long"}),
                 'Failed to sign request: MetaNet Client /createSignature returned HTTP 414: '
                 '"long"'),
    "an error in a 200": (FakeResponse(200, {"error": "payload too large"}),
                          'Failed to sign request: MetaNet Client /createSignature error: '
                          '"payload too large"'),
    "no answer in time": (requests.ReadTimeout("late"),
                          "Failed to sign request: MetaNet Client request to /createSignature "
                          "timed out. The wallet may be waiting for user approval."),
    "no signature in the answer": (FakeResponse(200, {"ok": True}),
                                   "Failed to sign request: Unexpected createSignature response "
                                   "(missing 'signature'): \"{'ok': True}\""),
}


@ENTRIES
@pytest.mark.parametrize("failure", SIGN_FAILURES)
def test_every_other_failure_to_sign_keeps_its_words(
        door, monkeypatch, capsys, entry, failure):  # noqa: F811
    outcome, words = SIGN_FAILURES[failure]
    _wallet(monkeypatch, sign=outcome)
    code, out, said = _run(monkeypatch, capsys, entry, "pay", "POST", REQUEST[1],
                           json.dumps(LARGE))
    assert code == 1 and "could not take a request this large" not in said
    if entry == "helpers":
        assert out == {"error": "AuthRequestError", "message": words}
    else:
        assert "Error: " + words in said.splitlines()


CHECK_FAILURES = {
    "HTTP 500": FakeResponse(500, {"message": "boom"}),
    "HTTP 400": FakeResponse(400, {"message": "no"}),
    "HTTP 414": FakeResponse(414, {"message": "long"}),
    "an error in a 200": FakeResponse(200, {"error": "payload too large"}),
    "no answer in time": requests.ReadTimeout("late"),
    "the connection dropped": requests.ConnectionError("reset"),
    "not valid": FakeResponse(200, {"valid": False}),
    "no word on it": FakeResponse(200, {}),
}


@ENTRIES
@pytest.mark.parametrize("failure", CHECK_FAILURES)
def test_every_other_failure_to_check_is_a_bad_signature_as_it_was(
        door, monkeypatch, capsys, entry, failure):  # noqa: F811
    _wallet(monkeypatch, check=CHECK_FAILURES[failure])
    door.polls.append(answer(200, LARGE))
    code, out, said = _run(monkeypatch, capsys, entry, "auth", "GET", FREE)
    assert code == 1 and "Response: 200 BAD SIGNATURE" in said
    assert "NOT VERIFIED" not in said and "could not take a request this large" not in said
    if entry == "helpers":
        assert out["verdict"] == "BAD SIGNATURE"


def test_a_413_to_any_other_wallet_call_keeps_its_words(door, monkeypatch, capsys):  # noqa: F811
    post = requests.post
    monkeypatch.setattr(requests, "post", lambda url, **kwargs: (
        TOO_LARGE if url.endswith("/createAction") else post(url, **kwargs)))
    code, out, said = _run(monkeypatch, capsys, "helpers", *PAY)
    assert code == 1 and "could not take a request this large" not in said
    assert "MetaNet Client /createAction returned HTTP 413: 'payload too large'" in out["message"]


def _paid_answer_unverified(door, monkeypatch, capsys, entry, check):  # noqa: F811
    """A paid call whose answers the wallet does not verify, ``check`` saying why: what it
    printed, its record, and what `retry-payment` then printed and left."""
    door.manifest = {}
    sizes = _wallet(monkeypatch, check=check)
    door.paid.extend([answer(200, LARGE)] * 12)
    first = _run(monkeypatch, capsys, entry, *PAY)
    [path] = payment.PENDING_DIR.glob("*.json")
    record = json.loads(path.read_text())
    again = _run(monkeypatch, capsys, entry, "retry-payment", *REQUEST)
    return first, record, again, json.loads(path.read_text()), sizes


@ENTRIES
def test_a_paid_answer_the_wallet_cannot_take_is_as_any_unverified_answer_with_its_own_words(
        door, monkeypatch, capsys, entry, tmp_path):  # noqa: F811
    first, record, again, after, sizes = _paid_answer_unverified(
        door, monkeypatch, capsys, entry, TOO_LARGE)
    size = max(sizes["verifySignature"])
    reason = "y" + CHECKING.format(200, size)
    for code, out, said in (first, again):
        assert code == 1 and len(door.actions) == 1
        assert f"the sends ran out: {reason}. " in said
        assert "BAD SIGNATURE" not in said and "no verified BRC-104 signature" not in said
        assert "Response: 200 NOT VERIFIED" in said
    # The record is the one an answer with a signature that does not check leaves.
    for kept in (record, after):
        assert kept["state"] == "presenting" and kept["answer_lost"] is True
        assert "last_answer" not in kept and "NOT VERIFIED" not in json.dumps(kept)
    assert (record["sends"], after["sends"]) == (4, 8)


@ENTRIES
def test_a_paid_answer_whose_signature_does_not_check_keeps_its_words(
        door, monkeypatch, capsys, entry):  # noqa: F811
    first, record, again, after, _ = _paid_answer_unverified(
        door, monkeypatch, capsys, entry, FakeResponse(200, {"valid": False}))
    for code, out, said in (first, again):
        assert code == 1 and len(door.actions) == 1
        assert "the sends ran out: the answer had no body or no verified BRC-104 signature" in said
        assert "Response: 200 BAD SIGNATURE" in said and "NOT VERIFIED" not in said
    assert (record["state"], record["answer_lost"], record["sends"], after["sends"]) == (
        "presenting", True, 4, 8)


@ENTRIES
def test_a_refusal_the_wallet_cannot_take_is_not_called_unsigned(
        door, monkeypatch, capsys, entry):  # noqa: F811
    door.manifest = {}
    sizes = _wallet(monkeypatch, check=TOO_LARGE)
    door.paid.append(answer(400, LARGE))
    code, out, said = _run(monkeypatch, capsys, entry, *PAY)
    size = max(sizes["verifySignature"])
    assert code == 1 and len(door.actions) == 1 and "unsigned" not in said
    assert f"the door answered HTTP 400, and y{CHECKING.format(400, size)}; " in said


@ENTRIES
@pytest.mark.parametrize("refusal", [TOO_LARGE, FakeResponse(500, {"message": "boom"})],
                         ids=["too large", "another failure"])
def test_a_paid_send_the_wallet_cannot_take_to_sign_says_so_and_another_failure_keeps_its_words(
        door, monkeypatch, capsys, entry, refusal):  # noqa: F811
    """The send that carries the payment is larger than the request that was quoted.  What
    this wallet did not sign was not sent, and the record counts no send of it."""
    door.manifest = {}
    signs = []                                  # not empty: this wallet signs any request
    sizes = _wallet(monkeypatch, sign=refusal,
                    large=lambda data: not signs and b"x-bsv-payment" in data)
    code, out, said = _run(monkeypatch, capsys, entry, *PAY)
    [record] = [json.loads(file.read_text()) for file in payment.PENDING_DIR.glob("*.json")]
    assert code == 1 and len(door.actions) == 1 and door.payments_presented() == []
    if refusal is TOO_LARGE:
        assert (record["state"], record["sends"]) == ("presenting", 0)
        assert "answer_lost" not in record
        assert f"Payment {TXID}: y{SIGNING.format(max(sizes['createSignature']))[1:]}" in said
        assert "this helper has not presented it to service.example.test" in said.lower()
        assert "presented it to service.example.test 4 times" not in said
        assert "no answer arrived" not in said and "the send" not in said
        # A later run says the same of it, and presents it once the wallet signs it.
        code, out, said = _run(monkeypatch, capsys, entry, "retry-payment", *REQUEST)
        assert code == 1 and "no answer arrived" not in said and "has not presented it" in said
        signs.append(True)
        door.paid.append(answer(200, KEPT))
        code, out, said = _run(monkeypatch, capsys, entry, *PAY)
        assert code == 0 and out["payment"]["txid"] == TXID and len(door.actions) == 1
    else:
        assert (record["state"], record["sends"], record["answer_lost"]) == (
            "presenting", 4, True)
        assert "the sends ran out: the send failed (AuthRequestError). " in said
        assert "could not take a request this large" not in said


@ENTRIES
def test_a_send_that_reached_the_door_stays_counted_when_the_next_signing_is_refused(
        door, monkeypatch, capsys, entry):  # noqa: F811
    """The door answered the send 401; the wallet does not sign the same request anew."""
    door.manifest = {}
    signed = []

    def large(data):
        if b"x-bsv-payment" not in data or b"POST" not in data:     # the send, to sign
            return False
        signed.append(data)
        return len(signed) > 1
    _wallet(monkeypatch, sign=TOO_LARGE, large=large)
    door.paid.append(answer(401, None, False))
    code, out, said = _run(monkeypatch, capsys, entry, *PAY)
    [record] = [json.loads(file.read_text()) for file in payment.PENDING_DIR.glob("*.json")]
    assert code == 1 and len(door.actions) == 1 and len(door.payments_presented()) == 1
    assert record["sends"] == 1 and "has not presented it" not in said


# --- two records of one request -------------------------------------------------------------------

NEWER = {"claim_id": "claim-of-the-newer", "owed_url": "https://service.example.test/owed/newer"}
OLDER = {"claim_id": "claim-of-the-older", "owed_url": "https://service.example.test/owed/older"}


@ENTRIES
@pytest.mark.parametrize("form", ["as 1.1.4 wrote it", "with its own id"])
@pytest.mark.parametrize("links", [None, OLDER], ids=["no link of its own", "links of its own"])
def test_a_stop_for_the_older_of_two_records_names_only_its_own_links(
        door, monkeypatch, capsys, entry, form, links):  # noqa: F811
    """The newer record was bought again and is passed over; the older one is the stop's."""
    more = {"state": "replayed-unconfirmed", "sends": 1}
    if form == "with its own id":
        more["request_id"] = "7a" * 16
    if links:
        more["door_routes"] = links
    path, record = _of_114(door, monkeypatch, capsys, **more)
    path.with_name(f"{SECOND}.json").write_text(json.dumps(
        {**record, "request_id": "9f" * 16, "txid": SECOND, "created_at": 2060,
         "state": "terminal-unresolved", "door_routes": NEWER, "bought_again_at": 2070}))
    code, out, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 1 and len(door.actions) == 1 and TXID in said
    assert "claim-of-the-newer" not in said and "/owed/newer" not in said
    if links and form == "with its own id":
        assert out["refund_links"] == OLDER and "claim-of-the-older" in said
    else:
        assert "refund_links" not in out


# --- an action's earlier requests -----------------------------------------------------------------

# How a run with --again ends with nothing known of its own request.
UNKNOWN_ENDS = {
    "no answer in time": LATE,
    "the connection dropped": DROPPED,
    "an error that names no txid": FakeResponse(500, {"message": "boom"}),
    "an answer that names no txid": {},
}
EARLIER_ONE = "Your wallet named txid {} for an earlier request of this action."
EARLIER_SOME = ("Your wallet's answers to earlier requests of this action have named txid {} "
                "and {}.")


@pytest.mark.parametrize("ends", UNKNOWN_ENDS)
@pytest.mark.parametrize("earlier", ["an error that named a txid", "sent"])
def test_a_run_with_again_that_learns_nothing_names_an_earlier_request_s_txid_as_that(
        asked, monkeypatch, capsys, ends, earlier):  # noqa: F811
    named = SECOND if earlier == "an error that named a txid" else TXID
    asked.how = FakeResponse(400, REVIEW) if named == SECOND else {"txid": TXID}
    _execute(monkeypatch, capsys)
    asked.how = UNKNOWN_ENDS[ends]
    code, out, said = _execute(monkeypatch, capsys, ACTION, "--again")
    assert code == 1 and len(asked.waits) == 2
    assert EARLIER_ONE.format(named) in out["message"]
    assert f"has named txid {named} for this action" not in out["message"]
    # A later run says the same of it.
    code, out, said = _execute(monkeypatch, capsys)
    assert code == 1 and len(asked.waits) == 2 and out["action"]["txid"] is None
    assert EARLIER_ONE.format(named) in out["message"]


@ENTRIES
def test_several_txids_of_earlier_requests_are_not_said_to_be_of_one_request(
        asked, monkeypatch, capsys, entry):  # noqa: F811
    asked.how = FakeResponse(400, dict(REVIEW, sendWithResults=[
        {"txid": OTHER_TXID, "status": "sending"}, {"txid": SECOND, "status": "sending"}]))
    _execute(monkeypatch, capsys)
    asked.how = LATE
    code, out, said = _execute(monkeypatch, capsys, ACTION, "--again")
    several = EARLIER_SOME.format(SECOND, OTHER_TXID)
    assert code == 1 and several in out["message"]
    for argv in (["retry-payment", json.dumps(ACTION)],
                 *([["execute-action", json.dumps(ACTION)]] if entry == "helpers" else [])):
        code, out, said = _run(monkeypatch, capsys, entry, *argv)
        assert code == 1 and len(asked.waits) == 2 and out["action"]["txid"] is None
        assert several in said and "for an earlier request of this action" not in said
