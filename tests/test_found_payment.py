"""1.1.8: a payment found is a payment presented, the wallet is waited on while
the quote lives, the lost answer's message names the record, and `retryable`
is read on a 503 only.

The wallet's createAction answer is lost; its listActions shows the action
later; a fake public source answers the transaction's BEEF.  Every test
counts one createAction: nothing here ever asks for a second payment.  No
real wallet or network is touched; the clock is the fixture's.
"""
from __future__ import annotations
import base64
import json
import os
import threading

import pytest
import requests

import test_payment_retry
from conftest import FakeResponse
from lib import beef, payment
from test_payment_retry import URL, server  # noqa: F401  (fixture)

OK = (200, {"ok": True}, True)
OTHER_SCRIPT = "76a914" + "00" * 20 + "88ac"
CHANGE_SCRIPT = "76a914" + "11" * 20 + "88ac"


# --- transactions and bundles, built as BRC-62 / BRC-74 lay them out ---

def _tx(inputs, outputs) -> bytes:
    out = [(1).to_bytes(4, "little"), bytes([len(inputs)])]
    for source, vout in inputs:
        out += [bytes.fromhex(source)[::-1], vout.to_bytes(4, "little"), b"\x01\x51",
                b"\xff\xff\xff\xff"]
    out.append(bytes([len(outputs)]))
    for sats, script in outputs:
        script = bytes.fromhex(script)
        out += [sats.to_bytes(8, "little"), bytes([len(script)]), script]
    out.append((0).to_bytes(4, "little"))
    return b"".join(out)


def _bump(txid: str) -> bytes:
    """A one-level proof holding ``txid`` at offset 0 (the door checks the root)."""
    return (b"\xfe" + (900000).to_bytes(4, "little") + b"\x01" + b"\x02"
            + b"\x00\x02" + bytes.fromhex(txid)[::-1] + b"\x01\x00" + os.urandom(32))


def _beef(bumps, txs, v2=False) -> bytes:
    """``txs``: (raw, bump index or None) or ("txid", hex) for a V2 txid-only entry."""
    out = [(beef.BEEF_V2 if v2 else beef.BEEF_V1).to_bytes(4, "little"), bytes([len(bumps)])]
    out += bumps
    out.append(bytes([len(txs)]))
    for raw, bump in txs:
        if raw == "txid":
            out += [b"\x02", bytes.fromhex(bump)[::-1]]
        elif v2:
            out += [b"\x00", raw] if bump is None else [b"\x01", bytes([bump]), raw]
        else:
            out += [raw, b"\x00"] if bump is None else [raw, b"\x01", bytes([bump])]
    return b"".join(out)


def _payment_bundle(script, sats=5, outputs=None):
    """A proven parent and the payment spending it: (payment txid, BEEF, parent raw)."""
    parent = _tx([("aa" * 32, 0)], [(10_000, OTHER_SCRIPT)])
    parent_id = beef.txid_of(parent)
    paying = _tx([(parent_id, 0)], outputs or [(sats, script), (9_000, CHANGE_SCRIPT)])
    return beef.txid_of(paying), _beef([_bump(parent_id)], [(parent, 0), (paying, None)]), parent, paying


# --- the wallet: createAction's answer is lost; listActions shows the action later ---

def _wallet(monkeypatch, server, create, listing):
    _, actions, _, _, now, _ = server
    real_post = requests.post
    seen = {"timeouts": []}

    def post(url, **kwargs):
        if url.endswith("/createAction"):
            actions.append(kwargs["json"])
            seen["timeouts"].append(kwargs.get("timeout"))
            return create(now, kwargs["json"])
        if url.endswith("/listActions"):
            total, rows = listing(now, actions)
            params = kwargs["json"]
            if params.get("limit") == 1 and "offset" not in params:
                return FakeResponse(body={"totalActions": total, "actions": []})
            start = params["offset"]
            return FakeResponse(body={"totalActions": total,
                                      "actions": rows[start:start + params["limit"]]})
        return real_post(url, **kwargs)

    monkeypatch.setattr(requests, "post", post)
    return seen


def _lost(now, params):
    raise requests.ReadTimeout("wallet answer lost")


def _found_after(seconds, made, status="unproven"):
    """A listing that shows the action from ``seconds`` after the first look."""
    first = []

    def listing(now, actions):
        first.append(now[0])
        older = [{"txid": "cd" * 32, "status": "completed",
                  "outputs": [{"lockingScript": OTHER_SCRIPT}]}] * 20
        if now[0] < first[0] + seconds or not made:
            return 20, older
        script = actions[0]["outputs"][0]["lockingScript"]
        return 21, older + [{"txid": made["txid"], "status": status,
                             "outputs": [{"lockingScript": script}]}]
    return listing


def _record():
    [path] = list(payment.PENDING_DIR.glob("*.json"))
    return path, json.loads(path.read_text())


def _make(monkeypatch, net, made, **kw):
    """Called with the payee script once createAction has been asked: the
    payment's transaction, and what the public source answers for it."""
    def build(script):
        txid, bundle, parent, paying = _payment_bundle(script, **kw)
        made.update(txid=txid, beef=bundle, parent=parent, paying=paying)
        net.beef[txid] = bundle.hex()
        # The fake door checks the record exists, by txid, before a paid send.
        monkeypatch.setattr(test_payment_retry, "TXID", txid)
    return build


# --- 1 and 2: found 30 seconds later, inside the quote: presented once, served ---

def test_lost_answer_found_30_seconds_later_is_presented_once(server, net, monkeypatch, capsys):
    outcomes, actions, calls, _, now, _ = server
    made = {}
    build = _make(monkeypatch, net, made)

    def create(now, params):
        build(params["outputs"][0]["lockingScript"])
        raise requests.ConnectionError("the wallet dropped the call")

    seen = _wallet(monkeypatch, server, create, _found_after(30, made))
    outcomes.append(OK)
    start = now[0]
    response = payment.paid_request("POST", URL, body='{"input": "hello"}')

    assert response.status_code == 200
    assert len(actions) == 1                       # one createAction, ever
    assert len(calls) == 2                         # the quote, then ONE paid send
    # The wallet was given the whole quote to answer, not a fixed 120 seconds.
    assert seen["timeouts"][0] > 290
    # Presented within one look of appearing (looks every FIND_INTERVAL seconds).
    assert 30 <= now[0] - start <= 30 + 2 * payment.FIND_INTERVAL
    sent = json.loads(calls[1][0]["x-bsv-payment"])
    atomic = base64.b64decode(sent["transaction"])
    assert atomic[:4] == b"\x01\x01\x01\x01" and atomic[4:36] == bytes.fromhex(made["txid"])[::-1]
    parsed = beef.parse_beef(atomic)
    assert [t["raw"] for t in parsed["txs"]] == [made["parent"], made["paying"]]
    assert sent["derivationPrefix"] == "test-quote"
    assert net.gets == [beef.TX_SOURCE.format(txid=made["txid"])]
    closed = payment.PENDING_DIR.parent / "closed" / f"{made['txid']}.json"
    record = json.loads(closed.read_text())
    assert record["state"] == "delivered" and record["transaction_source"] == beef.TX_SOURCE_HOST
    assert record["derivationSuffix"] == sent["derivationSuffix"]
    assert list(payment.PENDING_DIR.glob("*.json")) == []
    # Said once, however many looks it took.
    assert capsys.readouterr().err.count("Waiting for your wallet (approve the payment if it asks)") == 1


def test_retry_payment_presents_a_payment_found_while_its_quote_is_open(server, net, monkeypatch):
    """The helper was stopped while the wallet showed its sheet; retry-payment finds and presents."""
    outcomes, actions, calls, _, now, _ = server
    made = {}
    build = _make(monkeypatch, net, made)

    def create(now, params):
        build(params["outputs"][0]["lockingScript"])
        raise KeyboardInterrupt            # the agent's tool stopped the helper

    _wallet(monkeypatch, server, create, _found_after(0, made))
    with pytest.raises(KeyboardInterrupt):
        payment.paid_request("POST", URL)
    path, record = _record()
    assert record["state"] == "creating" and "payment" not in record
    outcomes.append(OK)
    response = payment.retry_payment(path)
    assert response.status_code == 200
    assert len(actions) == 1 and len(calls) == 2
    atomic = base64.b64decode(json.loads(calls[1][0]["x-bsv-payment"])["transaction"])
    assert atomic[4:36] == bytes.fromhex(made["txid"])[::-1]
    assert (payment.PENDING_DIR.parent / "closed" / f"{made['txid']}.json").exists()


# --- 1: the quote lapsed before the payment was found: one plain sentence ---

def test_found_after_the_quote_lapsed_says_one_sentence_and_pays_nothing_more(server, net, monkeypatch):
    outcomes, actions, calls, _, now, _ = server
    made = {}
    build = _make(monkeypatch, net, made)

    def create(now, params):
        build(params["outputs"][0]["lockingScript"])
        now[0] += 310                      # the owner approved after the quote ended
        raise requests.ReadTimeout("wallet answer lost")

    _wallet(monkeypatch, server, create, _found_after(0, made))
    with pytest.raises(payment.PaymentError) as exc:
        payment.paid_request("POST", URL)
    words = str(exc.value)
    path, record = _record()
    sentence, rest = words.split(" Record: ")
    assert sentence.startswith(f"Your wallet listed payment {made['txid']} of 5 sats to "
                               "service.example.test as sent (status unproven, asked at ")
    assert "This helper learned of it only after the quote ended" in sentence
    # What to do is pay's verdict: stop, and give the record to the operator.
    assert sentence.endswith(f"If the network has payment {made['txid']}, service.example.test's "
                             "operator can take it in or refund it from this record. Do not pay "
                             "again: give this record to service.example.test's operator.")
    assert "the money is not lost" not in sentence and "retry-payment" not in sentence
    assert rest == f"{path}."
    assert record["derivationSuffix"] not in words and "test-quote" not in words
    assert net.gets == [] and len(calls) == 1 and len(actions) == 1
    # Nothing left to run: not listed as open, and retry-payment presents nothing.
    assert payment.open_records() == []
    with pytest.raises(payment.PaymentError, match="Do not pay again"):
        payment.retry_payment(path)
    assert len(calls) == 1 and len(actions) == 1


# --- 1: the bytes' source gives a wrong transaction: refused, said ---

def _wrong(case, made, script):
    txid, bundle, parent, paying = _payment_bundle(script)
    if case == "another transaction":
        other = _payment_bundle(script, sats=6)
        return txid, other[1], "does not carry transaction"
    if case == "output 0 pays another script":
        txid, bundle, _, _ = _payment_bundle(script, outputs=[(5, OTHER_SCRIPT), (5, script)])
        return txid, bundle, "does not pay this payment's payee script"
    if case == "output 0 pays less":
        txid, bundle, _, _ = _payment_bundle(script, sats=4)
        return txid, bundle, "pays 4 sats, not the 5 quoted"
    if case == "ancestor missing":
        return txid, _beef([], [(paying, None)]), "lacks"
    if case == "proof for another transaction":
        return txid, _beef([_bump("ee" * 32)], [(parent, 0), (paying, None)]), "does not hold it"
    if case == "atomic for another transaction":
        return txid, (b"\x01\x01\x01\x01" + bytes.fromhex("ee" * 32) + bundle), "is for transaction"
    if case == "trailing bytes":
        return txid, bundle + b"\x00", "bytes after its end"
    if case == "not hex":
        return txid, None, "ends early"
    raise AssertionError(case)


@pytest.mark.parametrize("case", [
    "another transaction", "output 0 pays another script", "output 0 pays less",
    "ancestor missing", "proof for another transaction", "atomic for another transaction",
    "trailing bytes", "not hex"])
def test_a_wrong_transaction_from_the_source_is_refused(server, net, monkeypatch, case):
    outcomes, actions, calls, _, _, _ = server
    made = {}

    def create(now, params):
        txid, bundle, why = _wrong(case, made, params["outputs"][0]["lockingScript"])
        made.update(txid=txid, why=why)
        net.beef[txid] = "zz-not-hex" if bundle is None else bundle.hex()
        raise requests.ReadTimeout("wallet answer lost")

    _wallet(monkeypatch, server, create, _found_after(0, made))
    outcomes.append(OK)
    with pytest.raises(payment.PaymentError) as exc:
        payment.paid_request("POST", URL)
    words = str(exc.value)
    assert (f"this helper refused the transaction {beef.TX_SOURCE_HOST} gave" in words.lower()
            or f"this helper could not use what {beef.TX_SOURCE_HOST} gave" in words.lower()), words
    # Inside the quote: retry-payment can still present the same payment.
    assert made["why"] in words
    assert "`retry-payment` on this record presents this same payment again" in words
    _, record = _record()
    assert made["why"] in record["transaction_refused"] and "payment" not in record
    assert len(calls) == 1 and len(actions) == 1          # nothing presented, nothing paid again


def test_nothing_from_the_source_before_the_quote_ends(server, net, monkeypatch):
    """The source never answers (not indexed, rate-limited): asked until the quote ends."""
    outcomes, actions, calls, _, now, _ = server
    made = {}

    def create(now, params):
        made["txid"] = _payment_bundle(params["outputs"][0]["lockingScript"])[0]
        raise requests.ReadTimeout("lost")

    _wallet(monkeypatch, server, create, _found_after(0, made))
    with pytest.raises(payment.PaymentError,
                       match="public source api.whatsonchain.com did not have its transaction"):
        payment.paid_request("POST", URL)
    assert len(net.gets) > 50 and now[0] >= _record()[1]["expires_at"] - payment.FIND_INTERVAL
    assert len(calls) == 1 and len(actions) == 1


def test_a_payment_the_wallet_did_not_broadcast_is_not_fetched(server, net, monkeypatch):
    _, actions, calls, _, _, _ = server
    made = {"txid": "ab" * 32}
    _wallet(monkeypatch, server, _lost, _found_after(0, made, status="nosend"))
    with pytest.raises(payment.PaymentError, match="listed payment " + "ab" * 32 + " for this "
                       r"request as not yet sent \(status nosend") as exc:
        payment.paid_request("POST", URL)
    assert "answered with payment" not in str(exc.value)
    assert "This helper has not presented it" in str(exc.value)
    assert net.gets == [] and len(calls) == 1 and len(actions) == 1


# --- 2: the wait, and the one line that says so ---

def test_a_slow_wallet_is_waited_on_and_said_once(server, net, monkeypatch, capsys):
    """The wallet answers with its transaction after its owner approves: no lookup needed."""
    outcomes, actions, calls, _, _, _ = server
    monkeypatch.setattr(payment, "APPROVAL_NOTICE_AFTER", 0.05)
    seen = {}

    def create(now, params):
        threading.Event().wait(0.5)        # a real wait: the owner reads the sheet
        txid, bundle, _, _ = _payment_bundle(params["outputs"][0]["lockingScript"])
        monkeypatch.setattr(test_payment_retry, "TXID", txid)
        seen["txid"] = txid
        return FakeResponse(body={"txid": txid, "tx": list(bundle)})

    _wallet(monkeypatch, server, create, _found_after(0, {}))
    outcomes.append(OK)
    assert payment.paid_request("POST", URL).status_code == 200
    assert capsys.readouterr().err.count("Waiting for your wallet (approve the payment if it asks)") == 1
    assert len(actions) == 1 and len(calls) == 2 and net.gets == []


# --- 3: the lost answer's message names the record, not the derivation ---

def test_lost_answer_message_names_the_record_not_the_derivation(server, monkeypatch):
    _, actions, calls, _, _, _ = server
    _wallet(monkeypatch, server, _lost, _found_after(0, {}))
    with pytest.raises(payment.PaymentError) as exc:
        payment.paid_request("POST", URL)
    path, record = _record()
    words = str(exc.value)
    assert str(path) in words and "never make a new payment" in words
    for secret in (record["derivationPrefix"], record["derivationSuffix"],
                   record["locking_script"], record["server_identity_key"]):
        assert secret not in words
    assert len(actions) == 1 and len(calls) == 1


# --- 4: `retryable` is read on a 503 only ---

@pytest.mark.parametrize("status, sends", [(400, 1), (500, 1), (200, 1), (503, 2)])
def test_retryable_is_read_on_a_503_only(server, status, sends):
    outcomes, actions, calls, _, _, _ = server
    outcomes.extend([(status, {"code": "OTHER", "retryable": True}, True, {"Retry-After": "1"}), OK])
    response = payment.paid_request("POST", URL)
    assert len(calls) - 1 == sends and len(actions) == 1
    assert response.status_code == (200 if status in (200, 503) else status)


# --- the bundle reader on its own ---

def test_a_shared_ancestor_comes_before_both_its_children():
    """A diamond: the payment spends A and B, and B spends A too."""
    root = _tx([("aa" * 32, 0)], [(100, OTHER_SCRIPT), (100, OTHER_SCRIPT)])
    root_id = beef.txid_of(root)
    a = _tx([(root_id, 0)], [(90, OTHER_SCRIPT), (5, CHANGE_SCRIPT)])
    a_id = beef.txid_of(a)
    b = _tx([(root_id, 1), (a_id, 1)], [(90, OTHER_SCRIPT)])
    b_id = beef.txid_of(b)
    paying = _tx([(a_id, 0), (b_id, 0)], [(5, CHANGE_SCRIPT)])
    unrelated = "99" * 32
    bundle = _beef([_bump(root_id)], [(paying, None), ("txid", unrelated), (b, None), (a, None),
                                      (root, 0)], v2=True)
    atomic = beef.atomic_payment(bundle, beef.txid_of(paying), 0, CHANGE_SCRIPT, 5)
    order = [t["txid"] for t in beef.parse_beef(atomic)["txs"]]
    assert order[0] == root_id and order[-1] == beef.txid_of(paying)
    assert order.index(a_id) < order.index(b_id) and unrelated not in order
