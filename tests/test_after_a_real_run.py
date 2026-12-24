"""1.1.9, what a run with a real wallet and a real door showed (the shapes as the door sent them):

1. A receipt is asked of the wallet once, whichever way it came: before any receipt
   reaches the wallet (a paid answer's refund, a poll's, an owed link's, the route's
   `refund` in any state) the note that this wallet identity took that refund in is
   read.  Noted: the wallet is not asked, nothing is printed as newly received, the
   exit is that of an answer with no refund.  `import-refund` always asks.
2. A final answer replaces the links of the answers before it: a link an earlier
   answer named that was not final is not kept, printed or said once the door's final
   word arrives.  An open record keeps every link it was given.
3. A recovered answer says so: one line on the message channel and one fixed word
   (`recovered`) in the payment's outcome object.  An ordinary call prints neither.

The faked door of tests/test_payment_status.py.  No socket is reached.
"""
from __future__ import annotations

import base64
import json

import pytest
import requests

from lib import payment
from lib import refund as refund_mod
from test_payment_status import (JOB, RECEIPT, REFUND_TXID, SERVED, SERVER, TXID, URL,
                                 _closed, _open, _pay, answer, door)  # noqa: F401
from test_payment_status_fold import _refusing_wallet

KEPT_BODY = SERVED["answer"]["body"]
LOST = f"/owed/lost{TXID}"
# The door's 503 when its wallet server did not confirm the payment (as the run saw it).
UNCONFIRMED_503 = answer(503, {
    "claim_id": f"lost{TXID}", "code": "ERR_PAYMENT_UNCONFIRMED",
    "description": "The wallet server did not confirm this payment; it may have been taken. "
                   "Present the SAME payment again (never pay again): it will be served once. "
                   "If you stop here, GET owed_url to have it refunded.",
    "owed_url": LOST, "retryable": True, "status": "error"})
REFUNDED = {"state": "refunded", "txid": TXID, "poll_url": "/status/job-1", "refund": RECEIPT}


def _taken(door):
    """This wallet took the refund in before (as a poll's import notes it)."""
    refund_mod._mark_taken(REFUND_TXID)
    assert refund_mod.refund_taken(REFUND_TXID)


def _main(monkeypatch, entry, *argv):
    from test_every_ending import _main as run      # each script's stop as its process prints it
    return run(monkeypatch, entry, *argv)


# --- 1. a receipt is asked of the wallet once, whichever way it came ------------------------

def test_the_route_s_refunded_receipt_already_taken_in_is_not_asked_of_the_wallet_again(door):
    _taken(door)
    door.status.append(answer(200, REFUNDED))
    with pytest.raises(payment.PaymentError):
        _pay(door)
    assert door.imports == [], "the wallet was asked again for a refund it took in"
    (record,) = _closed(door)
    assert record["state"] == "refunded"


@pytest.mark.parametrize("entry", ["cli", "helpers"])
def test_auth_on_the_route_with_a_receipt_already_taken_in_asks_the_wallet_nothing(
        door, monkeypatch, capsys, entry):
    _taken(door)
    door.status.append(answer(200, REFUNDED))
    capsys.readouterr()
    code = _main(monkeypatch, entry, "auth", "GET", f"{SERVER}/payments/{TXID}")
    printed = capsys.readouterr()
    assert door.imports == [] and code == 0
    assert '"processed"' not in printed.out


def test_a_paid_answer_s_refund_already_taken_in_is_not_asked_again(door):
    _taken(door)
    door.paid.append(answer(200, {"result": "ok", "refund": RECEIPT}))
    response = payment.paid_request("POST", URL, body='{"input": "hello"}')
    assert door.imports == [] and getattr(response, "refund_result", None) is None
    (record,) = _closed(door)
    assert record["state"] == "delivered"


@pytest.mark.parametrize("beside", ["served", "job"])
def test_a_refund_beside_served_or_job_already_taken_in_is_not_asked_again(door, beside):
    _taken(door)
    door.status.append(answer(200, dict(SERVED if beside == "served" else JOB, refund=RECEIPT)))
    response = _pay(door)
    assert door.imports == [] and getattr(response, "refund_result", None) is None


def test_an_owed_link_s_receipt_already_taken_in_is_not_asked_again(door):
    _taken(door)
    door.status.append(answer(200, dict(SERVED, refund_owed={"claim_id": "c1",
                                                             "owed_url": LOST})))
    door.owed.append(answer(200, {"settled": True, "refund": RECEIPT}))
    _pay(door)
    assert door.imports == []


def test_a_refund_never_taken_in_is_asked_and_noted(door):
    door.status.append(answer(200, REFUNDED))
    with pytest.raises(payment.PaymentError):
        _pay(door)
    assert len(door.imports) == 1 and refund_mod.refund_taken(REFUND_TXID)


def test_a_refused_import_writes_no_note_and_is_asked_again(door, monkeypatch):
    _refusing_wallet(monkeypatch)
    door.status.append(answer(200, REFUNDED))
    with pytest.raises(payment.PaymentError):
        _pay(door)
    assert not refund_mod.refund_taken(REFUND_TXID)
    (record,) = _open(door)
    calls = []
    monkeypatch.setattr(refund_mod, "internalize_action",
                        lambda **kw: calls.append(kw) or {"accepted": True})
    path = payment.PENDING_DIR / f"{TXID}.json"
    assert payment.import_refund(path)["accepted"] is True and len(calls) == 1


def test_import_refund_always_asks_the_wallet_even_when_the_refund_is_noted(door, monkeypatch):
    """A buyer who restored a wallet from a backup must be able to take a refund in again."""
    _refusing_wallet(monkeypatch)
    door.status.append(answer(200, REFUNDED))
    with pytest.raises(payment.PaymentError):
        _pay(door)
    _taken(door)
    calls = []
    monkeypatch.setattr(refund_mod, "internalize_action",
                        lambda **kw: calls.append(kw) or {"accepted": True})
    payment.import_refund(payment.PENDING_DIR / f"{TXID}.json")
    assert len(calls) == 1


# --- 2. a final answer replaces the links of the answers before it -------------------------

def _no_lost_link(response, record):
    assert LOST not in json.dumps(record.get("door_routes") or {})
    assert getattr(response, "refund_links", None) in (None, {})
    assert LOST not in response.payment_state["message"]


def test_a_payment_served_after_the_door_s_unconfirmed_names_no_owed_link(door):
    door.paid[:] = [UNCONFIRMED_503, answer(200, KEPT_BODY)]
    response = payment.paid_request("POST", URL, body='{"input": "hello"}')
    (record,) = _closed(door)
    assert response.status_code == 200 and record["state"] == "delivered"
    _no_lost_link(response, record)


def test_the_route_s_served_after_an_unconfirmed_answer_names_no_owed_link(door):
    door.paid[:] = [UNCONFIRMED_503, requests.ConnectionError("lost"),
                    answer(409, {"code": "ERR_PAYMENT_REPLAYED"})]
    door.status.append(answer(200, SERVED))
    door.paid.append(answer(409, {"code": "ERR_PAYMENT_REPLAYED"}))
    response = payment.paid_request("POST", URL, body='{"input": "hello"}')
    (record,) = _closed(door)
    _no_lost_link(response, record)


def test_a_final_answer_keeps_the_links_it_names_itself(door):
    door.paid[:] = [UNCONFIRMED_503, answer(200, {"job_id": "j1", "poll_url": "/status/j1",
                                                  "claim_id": "c2"})]
    payment.paid_request("POST", URL, body='{"input": "hello"}')
    (record,) = _closed(door)
    assert record["door_routes"] == {"job_id": "j1", "poll_url": SERVER + "/status/j1",
                                     "claim_id": "c2"}


def test_an_open_record_keeps_every_link_it_was_given(door, monkeypatch):
    monkeypatch.setattr(payment, "_ask_door", lambda record, path: None)
    door.paid[:] = [UNCONFIRMED_503, answer(500, {"code": "ERR_INTERNAL"})]
    ended = payment.paid_request("POST", URL, body='{"input": "hello"}')
    (record,) = _open(door)
    assert ended.status_code == 500 and record["state"] == "terminal-unresolved"
    assert record["door_routes"]["owed_url"] == SERVER + LOST
    assert ended.refund_links["owed_url"] == SERVER + LOST


# --- 3. a recovered answer says so --------------------------------------------------------

@pytest.mark.parametrize("entry", ["cli", "helpers"])
def test_an_answer_got_by_presenting_the_same_payment_again_says_so(
        door, monkeypatch, capsys, entry):
    door.paid.extend([requests.ConnectionError("lost"), answer(200, KEPT_BODY)])
    capsys.readouterr()
    assert _main(monkeypatch, entry, "pay", "POST", URL, '{"input": "hello"}') == 0
    printed = capsys.readouterr()
    assert len(door.actions) == 1
    assert '"recovered": "presented_again"' in printed.out
    assert "the first answer did not arrive" in printed.err.lower()
    assert "same payment" in printed.err and "no second payment" in printed.err


@pytest.mark.parametrize("entry", ["cli", "helpers"])
def test_an_answer_from_the_door_s_kept_copy_says_so(door, monkeypatch, capsys, entry):
    door.paid.extend([requests.ConnectionError("lost"),
                      answer(409, {"code": "ERR_PAYMENT_REPLAYED"})])
    door.status.append(answer(200, SERVED))
    capsys.readouterr()
    assert _main(monkeypatch, entry, "pay", "POST", URL, '{"input": "hello"}') == 0
    printed = capsys.readouterr()
    assert len(door.actions) == 1
    assert '"recovered": "door_kept_copy"' in printed.out
    assert "the first answer did not arrive" in printed.err.lower()
    assert "kept copy" in printed.err and "no second payment" in printed.err


@pytest.mark.parametrize("entry", ["cli", "helpers"])
def test_an_ordinary_paid_call_prints_neither(door, monkeypatch, capsys, entry):
    door.paid.append(answer(200, KEPT_BODY))
    capsys.readouterr()
    assert _main(monkeypatch, entry, "pay", "POST", URL, '{"input": "hello"}') == 0
    printed = capsys.readouterr()
    assert '"recovered"' not in printed.out
    assert "did not arrive" not in printed.err


def test_an_answer_after_the_door_s_unconfirmed_is_not_a_recovered_one(door):
    door.paid[:] = [UNCONFIRMED_503, answer(200, KEPT_BODY)]
    response = payment.paid_request("POST", URL, body='{"input": "hello"}')
    assert "recovered" not in response.payment_state


# --- the two notes -------------------------------------------------------------------------

@pytest.mark.parametrize("entry", ["helpers", "cli"])
def test_retry_payment_on_the_printed_path_of_another_identity_s_closed_record_prints_none_of_it(
        door, monkeypatch, capsys, use_wallet, entry):
    """The printed `pending/<request id>.json` path of a record that has since closed, given
    by another wallet identity: the identity is compared before the record is read out."""
    from test_payment_status_fold import OWED, UNKEPT, UNSETTLED
    door.paid.append(answer(409, {"code": "ERR_PAYMENT_REPLAYED"}))
    door.status.append(answer(200, dict(UNKEPT, refund_owed=OWED)))
    door.owed.append(UNSETTLED)
    with pytest.raises(payment.PaymentError):
        _pay(door)
    (record,) = _closed(door)
    printed_path = payment.PENDING_DIR / f"{record['request_id']}.json"
    use_wallet("http://localhost:3322")
    capsys.readouterr()
    code = _main(monkeypatch, entry, "retry-payment", str(printed_path))
    seen = capsys.readouterr()
    said = seen.out + seen.err
    assert code == 1 and "wallet identity that created this payment" in said
    assert TXID not in said and OWED["claim_id"] not in said and "closed" not in said


def test_retry_payment_on_its_own_since_closed_record_still_says_it_is_closed(
        door, monkeypatch, capsys):
    from test_payment_status_fold import UNKEPT
    door.paid.append(answer(409, {"code": "ERR_PAYMENT_REPLAYED"}))
    door.status.append(answer(200, UNKEPT))
    with pytest.raises(payment.PaymentError):
        _pay(door)
    (record,) = _closed(door)
    with pytest.raises(payment.PaymentError) as stop:
        payment.retry_payment(payment.PENDING_DIR / f"{record['request_id']}.json")
    assert "has been closed" in str(stop.value)


@pytest.mark.parametrize("entry", ["helpers", "cli"])
def test_upload_s_answer_carries_the_refund_taken_in_beside_it(
        door, monkeypatch, capsys, tmp_path, entry):
    from test_every_ending import UPLOADED, _as_command
    argv = _as_command("upload", door, monkeypatch, tmp_path)
    door.paid[:] = [answer(200, dict(UPLOADED, refund=RECEIPT))]
    capsys.readouterr()
    assert _main(monkeypatch, entry, *argv) == 0
    out = capsys.readouterr().out
    docs = [json.loads(line) for line in [out] if line.strip()]
    (result,) = docs
    assert result["refund"] == {"processed": True, "accepted": True, "satoshis": 3,
                                "txid": REFUND_TXID}
    assert len(door.imports) == 1


def test_a_receipt_reaches_the_wallet_only_through_process_refund_and_only_import_refund_skips_the_note():
    """Every path a receipt can reach the wallet by, read from the code: internalizeAction
    is called in one function (process_refund, which reads the note first), and every
    caller of that function but `import-refund` lets it read the note."""
    import ast
    from pathlib import Path
    root = Path(payment.__file__).resolve().parents[1]
    files = [*root.glob("*.py"), *(root / "lib").glob("*.py"), *(root / "scripts").glob("*.py")]
    wallet, callers = [], []
    for path in files:
        tree = ast.parse(path.read_text())
        for func in ast.walk(tree):
            if not isinstance(func, ast.FunctionDef):
                continue
            for node in ast.walk(func):
                if not isinstance(node, ast.Call):
                    continue
                name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                if name == "internalize_action" and path.name != "metanet.py":
                    wallet.append((path.name, func.name))
                if name == "process_refund":
                    skips = any(k.arg == "ask_always" for k in node.keywords)
                    callers.append((path.name, func.name, skips))
                if isinstance(node.func, ast.Name) and node.func.id == "_call" and any(
                        isinstance(a, ast.Constant) and a.value == "internalizeAction"
                        for a in node.args) and func.name != "internalize_action":
                    wallet.append((path.name, func.name))
    assert wallet == [("refund.py", "process_refund")]
    assert sorted(callers) == [
        ("payment.py", "_answer", False),            # a paid answer's refund (and a kept one's)
        ("payment.py", "import_refund", False),      # one inside the same saved answer
        ("payment.py", "import_refund", True),       # `import-refund`: always asks
        ("payment_status.py", "_take_refund", False),  # the route's `refund`, any state
        ("refund.py", "import_served_refund", False),  # `auth` (a poll, the route), an owed link
    ]
