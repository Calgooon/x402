"""1.1.9, the last fold:

1. The note that this wallet identity took a refund in is named by the transaction the
   receipt carries (its Atomic BEEF subject, read from the bytes), not by the receipt's
   `txid` field.  A receipt whose transaction cannot be read, or whose transaction's own
   id is not its `txid`, is always offered to the wallet: no note is read or written.
2. `import-refund` always asks the wallet, a saved file marked imported too.
3. An owed link is dropped only when the refund it served is in this wallet: taken in
   before, or taken in now.  A refund the wallet refused keeps its link owed.
4. After a final answer no earlier link comes back.
5. One path to the wallet, held against aliases; a kept answer's own owed link is kept.
6. A job given back, and a delivered job's one read, say the answer came from asking
   the door.

The faked door of tests/test_payment_status.py.  No socket is reached.
"""
from __future__ import annotations

import ast
import inspect
import json
from pathlib import Path

import pytest
import requests

from conftest import atomic_tx
from lib import payment
from lib import refund as refund_mod
from test_payment_status import (DELIVERED_JOB, JOB, KEPT, POLL, RECEIPT, REFUND_TXID, SERVED, SERVER, TXID, URL,
                                 _closed, _open, _pay, answer, door)  # noqa: F401
from test_payment_status_fold import LOST, UNCONFIRMED, _left_open, _pay_later, _refusing_wallet


def _receipt(**changes):
    return refund_mod.parse_refund({"refund": dict(RECEIPT, **changes)})


# --- 1. the note is named by the transaction ------------------------------------------------

def test_two_different_transactions_under_one_stated_txid_both_reach_the_wallet(door):
    other, _ = atomic_tx(b"a later, different refund")
    refund_mod.process_refund(_receipt())
    refund_mod.process_refund(_receipt(transaction=other))     # the same stated txid
    assert len(door.imports) == 2, "a different refund under a noted txid was skipped"


def test_the_same_transaction_twice_is_asked_of_the_wallet_once(door):
    refund_mod.process_refund(_receipt())
    assert refund_mod.process_refund(_receipt()) == refund_mod.TAKEN_BEFORE
    assert len(door.imports) == 1


def test_a_stated_txid_that_is_not_the_transaction_s_is_asked_every_time(door):
    stated = "ab" * 32
    for _ in range(3):
        refund_mod.process_refund(_receipt(txid=stated))
    assert len(door.imports) == 3
    assert not refund_mod.refund_taken(stated) and not refund_mod.refund_taken(REFUND_TXID)


def test_a_transaction_that_cannot_be_read_is_asked_every_time_and_noted_never(door):
    import base64
    for _ in range(2):
        refund_mod.process_refund(_receipt(transaction=base64.b64encode(b"not a beef").decode()))
    assert len(door.imports) == 2 and not refund_mod.refund_taken(REFUND_TXID)


def test_a_header_naming_a_transaction_the_bundle_does_not_carry_names_no_note(door):
    """The name is the subject only when the bundle carries a transaction whose own
    bytes hash to it: a header alone names nothing, and the wallet is asked."""
    import base64
    other, _ = atomic_tx(b"another refund")
    refund_mod._mark_taken(REFUND_TXID)
    raw = bytearray(base64.b64decode(other))
    raw[4:36] = bytes.fromhex(REFUND_TXID)[::-1]       # the subject says REFUND_TXID
    relabelled = _receipt(transaction=base64.b64encode(bytes(raw)).decode())
    assert refund_mod.receipt_name(relabelled) is None
    refund_mod.process_refund(relabelled)
    assert len(door.imports) == 1, "a receipt was skipped on a header its bundle does not carry"


def test_a_note_written_by_the_earlier_rule_for_an_honest_receipt_is_still_found(door):
    refund_mod._mark_taken(REFUND_TXID)             # 209dd0d's name: the receipt's txid
    assert refund_mod.process_refund(_receipt()) == refund_mod.TAKEN_BEFORE
    assert door.imports == []


def test_the_saved_refund_lookup_follows_the_same_rule(door):
    """A saved refund record of this identity, imported, is named by a door's txid: it
    skips a receipt only when the refund it holds is that receipt's own transaction."""
    import base64
    from lib.metanet import get_identity_key
    other, _ = atomic_tx(b"another")
    payment._ensure_dirs()
    saved = payment.PENDING_DIR / f"refund-{REFUND_TXID}.json"

    def save(transaction):
        body = json.dumps({"refund": dict(RECEIPT, transaction=transaction)}).encode()
        saved.write_text(json.dumps({
            "state": "refund-not-imported", "refund_txid": REFUND_TXID, "refund_imported": True,
            "identity_key": get_identity_key(),
            "response": {"status": 200, "body": base64.b64encode(body).decode()}}))

    save(other)                         # another transaction, saved under this txid
    refund_mod.process_refund(_receipt())
    assert len(door.imports) == 1, "a saved file of another transaction skipped this one"
    refund_mod.process_refund(_receipt(transaction=other))
    assert len(door.imports) == 2
    for path in (payment.PENDING_DIR.parent / "refunds").rglob("*"):
        path.is_file() and path.unlink()
    save(RECEIPT["transaction"])        # this very transaction, imported by hand
    assert refund_mod.process_refund(_receipt()) == refund_mod.TAKEN_BEFORE
    assert len(door.imports) == 2


# --- 2. import-refund always asks -----------------------------------------------------------

def test_import_refund_asks_the_wallet_for_a_saved_file_marked_imported(door, monkeypatch):
    _refusing_wallet(monkeypatch)
    door.status.append(answer(200, {"state": "refunded", "txid": TXID, "refund": RECEIPT}))
    with pytest.raises(payment.PaymentError):
        _pay(door)
    calls = []
    monkeypatch.setattr(refund_mod, "internalize_action",
                        lambda **kw: calls.append(kw) or {"accepted": True})
    path = payment.PENDING_DIR / f"{TXID}.json"
    assert payment.import_refund(path)["accepted"] is True
    assert json.loads(path.read_text())["refund_imported"] is True
    assert payment.import_refund(path)["accepted"] is True
    assert len(calls) == 2, "import-refund answered from the file without asking the wallet"


# --- 3. a refund taken in before is not worded as owed --------------------------------------

@pytest.mark.parametrize("beside", ["served", "job"])
def test_an_owed_link_serving_a_refund_taken_in_before_says_nothing_owed(door, capsys, beside):
    refund_mod._mark_taken(REFUND_TXID)
    owed = {"claim_id": "c1", "owed_url": LOST}
    door.status.append(answer(200, dict(SERVED if beside == "served" else JOB, refund_owed=owed)))
    door.owed.append(answer(200, {"settled": True, "refund": RECEIPT}))
    capsys.readouterr()
    response = _pay(door)
    err = capsys.readouterr().err
    assert door.imports == [] and len(door.asked(SERVER + LOST)) == 1
    assert getattr(response, "refund_result", None) is None
    assert "is owed at" not in err
    (record,) = _closed(door)
    assert "owed_url" not in record.get("door_routes", {})
    assert payment.refund_links(record) == {}


@pytest.mark.parametrize("beside", ["served", "job"])
def test_an_owed_link_whose_refund_the_wallet_refused_stays_owed(door, monkeypatch, beside):
    _refusing_wallet(monkeypatch)
    owed = {"claim_id": "c1", "owed_url": LOST}
    door.status.append(answer(200, dict(SERVED if beside == "served" else JOB, refund_owed=owed)))
    door.owed.append(answer(200, {"settled": True, "refund": RECEIPT}))
    response = _pay(door)
    assert len(door.asked(SERVER + LOST)) == 1
    (record,) = [r for r in _open(door) if r.get("txid") == TXID]
    assert payment.refund_links(record) == {"claim_id": "c1", "owed_url": SERVER + LOST}
    assert record.get("door_routes", {}).get("owed_url") == SERVER + LOST
    assert "import-refund" in json.dumps(response.refund_result)


@pytest.mark.parametrize("beside", ["served", "job"])
def test_an_owed_link_whose_refund_is_taken_in_now_is_not_kept(door, beside):
    owed = {"claim_id": "c1", "owed_url": LOST}
    door.status.append(answer(200, dict(SERVED if beside == "served" else JOB, refund_owed=owed)))
    door.owed.append(answer(200, {"settled": True, "refund": RECEIPT}))
    _pay(door)
    (record,) = _closed(door)
    assert len(door.imports) == 1
    assert "owed_url" not in record.get("door_routes", {})
    assert payment.refund_links(record) == {}


# --- 4. after a final answer no earlier link comes back -------------------------------------

def test_an_owed_link_s_receipt_after_the_quote_keeps_no_earlier_link(door):
    _left_open(door, "first run stopped")
    door.status.extend([answer(200, UNCONFIRMED)] * 30)
    door.owed.append(answer(200, {"settled": True, "refund": RECEIPT}))
    with pytest.raises(payment.PaymentError):
        _pay_later(door)
    (record,) = _closed(door)
    assert record["state"] == "refunded"
    assert "owed_url" not in record.get("door_routes", {}), "the unconfirmed link came back"


# --- 5. what the readers' mutations showed unheld -------------------------------------------

def test_one_path_to_the_wallet_holds_against_aliases_and_names_as_strings():
    """No module but metanet.py names the wallet's import method as a string, no module
    but refund.py names internalize_action at all (an import, an alias, an attribute),
    and process_refund's ask_always can only be passed by name."""
    root = Path(payment.__file__).resolve().parents[1]
    files = [*root.glob("*.py"), *(root / "lib").glob("*.py"), *(root / "scripts").glob("*.py")]
    named, strings = set(), set()
    for path in files:
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Constant) and node.value in ("internalizeAction",
                                                                 "internalize_action"):
                strings.add(path.name)
            if isinstance(node, ast.Name) and node.id == "internalize_action" or \
                    isinstance(node, ast.Attribute) and node.attr == "internalize_action" or \
                    isinstance(node, ast.alias) and node.name == "internalize_action":
                named.add(path.name)
    assert strings <= {"metanet.py"}, strings
    assert named - {"metanet.py"} == {"refund.py"}, named
    ask = inspect.signature(refund_mod.process_refund).parameters["ask_always"]
    assert ask.kind is inspect.Parameter.KEYWORD_ONLY


def test_a_kept_answer_s_own_owed_link_is_kept_in_the_record_and_refund_links(door):
    excess = {"claim_id": "excess" + TXID, "owed_url": f"/owed/excess{TXID}"}
    served = dict(SERVED, answer={"status": 200, "body": dict(KEPT, **excess)})
    door.status.append(answer(200, served))
    _pay(door)
    (record,) = _closed(door)
    assert payment.refund_links(record) == {"claim_id": excess["claim_id"],
                                            "owed_url": SERVER + excess["owed_url"]}


# --- 6. words ---------------------------------------------------------------------------------

@pytest.mark.parametrize("entry", ["cli", "helpers"])
def test_a_job_given_back_says_it_came_from_asking_the_door(door, monkeypatch, capsys, entry):
    from test_after_a_real_run import _main
    door.paid.extend([requests.ConnectionError("lost"),
                      answer(409, {"code": "ERR_PAYMENT_REPLAYED"})])
    door.status.append(answer(200, JOB))
    capsys.readouterr()
    assert _main(monkeypatch, entry, "pay", "POST", URL, '{"input": "hello"}') == 0
    printed = capsys.readouterr()
    assert '"recovered": "door_kept_copy"' in printed.out
    assert "kept copy" not in printed.err
    assert "came from asking the door" in printed.err and "no second payment" in printed.err


@pytest.mark.parametrize("entry", ["cli", "helpers"])
def test_a_delivered_job_s_one_read_says_it_came_from_asking_the_door(
        door, monkeypatch, capsys, entry):
    from test_after_a_real_run import _main
    door.paid.extend([requests.ConnectionError("lost"),
                      answer(409, {"code": "ERR_PAYMENT_REPLAYED"})])
    door.status.append(answer(200, DELIVERED_JOB))
    door.polls.append(answer(200, {"status": "done", "result": {"video": "v"}}))
    capsys.readouterr()
    assert _main(monkeypatch, entry, "pay", "POST", URL, '{"input": "hello"}') == 0
    printed = capsys.readouterr()
    assert len(door.asked(POLL)) == 1
    assert '"recovered": "door_kept_copy"' in printed.out
    assert "kept copy" not in printed.err
    assert "came from asking the door" in printed.err and "no second payment" in printed.err
