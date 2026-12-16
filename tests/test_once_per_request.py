"""`pay` is once-only per request while that request has an open record.

Before a 402 is asked for, `paid_request` looks in ~/.x402/pending/ for a
record of the same request (door, method, path and query, body sha256, same
wallet identity): it resumes it (never a second createAction), stops when its
payment exists and can no longer be delivered (unless `pay_again`), or goes
on.  Also: the line naming the record before createAction, the waiting
words, the txid saved before the fetch, one lock per record, the public
source's bounds, an unsent payment's words, and the BUMP's one root.  No real
wallet or network is touched; the clock is the fixture's.
"""
from __future__ import annotations
import json
import sys
import threading
import time as real_time

import pytest
import requests

import test_payment_retry
from conftest import FakeResponse
from lib import beef, payment
from test_found_payment import (OK, _bump, _found_after, _make, _payment_bundle, _record,
                                _wallet)
from test_payment_retry import URL, server  # noqa: F401  (fixture)


def _kill_after_build(build):
    def create(now, params):
        build(params["outputs"][0]["lockingScript"])
        raise KeyboardInterrupt            # the agent's tool killed the helper mid-wait
    return create


def _pays_for_real(monkeypatch, first):
    """createAction: ``first`` for the first call, a real payment for later ones."""
    def create(now, params):
        if not first.get("used"):
            first["used"] = True
            return first["create"](now, params)
        txid, bundle, _, _ = _payment_bundle(params["outputs"][0]["lockingScript"])
        monkeypatch.setattr(test_payment_retry, "TXID", txid)
        return FakeResponse(body={"txid": txid, "tx": list(bundle)})
    return create


# --- A (i), B, C: a killed pay, then pay again for the same request ---

def test_pay_twice_after_a_kill_makes_one_payment_and_is_served(server, net, monkeypatch, capsys):
    outcomes, actions, calls, _, _, _ = server
    made = {}
    _wallet(monkeypatch, server, _kill_after_build(_make(monkeypatch, net, made)),
            _found_after(0, made))
    with pytest.raises(KeyboardInterrupt):
        payment.paid_request("POST", URL, body='{"input": "hello"}')
    path, record = _record()
    assert record["state"] == "creating" and len(actions) == 1 and len(calls) == 1

    outcomes.append(OK)
    response = payment.paid_request("POST", URL, body='{ "input" : "hello" }')
    assert response.status_code == 200
    assert len(actions) == 1                       # ONE createAction in all
    assert len(calls) == 2                         # no second quote: the one paid send
    err = capsys.readouterr().err
    assert f"Resuming payment {path}" in err
    assert (f"Your wallet listed payment {made['txid']} of 5 sats to service.example.test as "
            "sent (status") in err
    assert "This helper is presenting it to service.example.test now." in err
    assert "approve" not in err.split("Resuming")[1]   # the wallet had paid: no prompt named
    assert (payment.PENDING_DIR.parent / "closed" / f"{made['txid']}.json").exists()


def test_a_killed_pay_has_already_printed_the_record_and_the_command(server, net, monkeypatch,
                                                                       capsys):
    _, actions, _, _, _, _ = server
    seen = {}

    def create(now, params):
        seen["err"] = capsys.readouterr().err      # all a kill would leave
        raise KeyboardInterrupt

    _wallet(monkeypatch, server, create, _found_after(0, {}))
    with pytest.raises(KeyboardInterrupt):
        payment.paid_request("POST", URL)
    path, _ = _record()
    command = payment._recovery_command(path, "retry-payment")
    [line] = [line for line in seen["err"].splitlines() if str(path) in line]
    assert command in line and line.startswith("Paying 5 sats to service.example.test")
    assert len(actions) == 1


def test_a_different_request_is_not_resumed(server, net, monkeypatch):
    outcomes, actions, calls, _, _, _ = server
    first = {"create": _kill_after_build(_make(monkeypatch, net, {}))}
    _wallet(monkeypatch, server, _pays_for_real(monkeypatch, first), _found_after(0, {}))
    with pytest.raises(KeyboardInterrupt):
        payment.paid_request("POST", URL, body='{"input": "hello"}')
    calls.clear()
    outcomes.append(OK)
    assert payment.paid_request("POST", URL, body='{"input": "other"}').status_code == 200
    assert len(actions) == 2                       # another body is another request


# --- A (ii): an undelivered payment stops pay; --pay-again buys on purpose ---

def test_an_undelivered_payment_stops_pay_and_the_flag_buys_again(server, net, monkeypatch):
    outcomes, actions, calls, _, now, _ = server
    made = {}
    build = _make(monkeypatch, net, made)

    def lapsed(now, params):
        build(params["outputs"][0]["lockingScript"])
        now[0] += 310                              # approved after the quote ended
        raise requests.ReadTimeout("wallet answer lost")

    first = {"create": lapsed}
    _wallet(monkeypatch, server, _pays_for_real(monkeypatch, first), _found_after(0, made))
    with pytest.raises(payment.PaymentError):
        payment.paid_request("POST", URL)
    path, record = _record()
    assert next(iter(record)) == "UNDELIVERED"     # first in the file
    assert record["UNDELIVERED"] == record["recovery_message"]

    with pytest.raises(payment.PaymentError) as exc:
        payment.paid_request("POST", URL)
    words = str(exc.value)
    assert words.startswith("An earlier record for this request is not settled")
    assert f"Your wallet listed payment {made['txid']} of 5 sats" in words
    assert f"Record: {path}" in words and "add --pay-again" in words
    assert len(actions) == 1 and len(calls) == 1   # no quote, no payment

    calls.clear()
    outcomes.append(OK)
    assert payment.paid_request("POST", URL, pay_again=True).status_code == 200
    assert len(actions) == 2
    kept = json.loads(path.read_text())            # the earlier record stays, for the operator
    assert kept["bought_again_at"] and kept["UNDELIVERED"]
    calls.clear()
    outcomes.append(OK)
    assert payment.paid_request("POST", URL).status_code == 200   # no longer blocks
    assert len(actions) == 3


def test_the_cli_names_the_flag(server, net, monkeypatch, capsys):
    import cli
    args = cli.build_parser().parse_args(["pay", "POST", URL, "--pay-again"])
    assert args.pay_again is True
    assert cli.build_parser().parse_args(["upload", "f.txt", "--pay-again"]).pay_again is True


def test_an_unsent_payment_after_its_quote_stops_with_its_own_words(server, net, monkeypatch):
    outcomes, actions, calls, _, now, _ = server
    made = {"txid": "ab" * 32}

    def create(now, params):
        raise KeyboardInterrupt

    _wallet(monkeypatch, server, create, _found_after(0, made, status="unprocessed"))
    with pytest.raises(KeyboardInterrupt):
        payment.paid_request("POST", URL)
    now[0] += 400
    with pytest.raises(payment.PaymentError) as exc:
        payment.paid_request("POST", URL)
    words = str(exc.value)
    assert "listed payment " + "ab" * 32 + " for this request as not yet sent" in words
    assert "This helper has not presented it" in words and "answered with payment" not in words
    assert "Do not pay again" in words
    assert len(actions) == 1 and len(calls) == 1


@pytest.mark.parametrize("status", ["unprocessed", "unsigned", "nosend"])
def test_an_unsent_payment_is_never_called_made(server, net, monkeypatch, status):
    _, actions, calls, _, _, _ = server
    made = {"txid": "ab" * 32}

    def lost(now, params):
        raise requests.ReadTimeout("lost")

    _wallet(monkeypatch, server, lost, _found_after(0, made, status=status))
    with pytest.raises(payment.PaymentError) as exc:
        payment.paid_request("POST", URL)
    assert "as not yet sent" in str(exc.value)
    assert "answered with payment" not in str(exc.value)
    assert net.gets == [] and len(calls) == 1


# --- A (iii): what does not block ---

def test_a_served_request_can_be_bought_again(server):
    outcomes, actions, calls, _, _, _ = server
    outcomes.append(OK)
    assert payment.paid_request("POST", URL).status_code == 200
    calls.clear()
    outcomes.append(OK)
    assert payment.paid_request("POST", URL).status_code == 200
    assert len(actions) == 2


def test_a_wallet_refusal_does_not_block(server, net, monkeypatch):
    outcomes, actions, calls, _, _, _ = server

    def refuse(now, params):
        return FakeResponse(400, {"message": "the owner said no"})

    first = {"create": refuse}
    _wallet(monkeypatch, server, _pays_for_real(monkeypatch, first), lambda now, a: (0, []))
    with pytest.raises(payment.PaymentError, match="answered that it refused to make the payment"):
        payment.paid_request("POST", URL)
    calls.clear()
    outcomes.append(OK)
    assert payment.paid_request("POST", URL).status_code == 200
    assert len(actions) == 2


def test_a_dead_quote_with_nothing_listed_is_closed_and_pay_goes_on(server, net, monkeypatch):
    outcomes, actions, calls, _, now, _ = server

    def killed(now, params):
        raise KeyboardInterrupt

    first = {"create": killed}
    _wallet(monkeypatch, server, _pays_for_real(monkeypatch, first), lambda now, a: (0, []))
    with pytest.raises(KeyboardInterrupt):
        payment.paid_request("POST", URL)
    path, _ = _record()
    # Its call ended with no answer: for 15 minutes after the quote a sheet may be open.
    now[0] += 300 + payment.SHEET_GRACE + 1
    calls.clear()
    outcomes.append(OK)
    assert payment.paid_request("POST", URL).status_code == 200
    assert len(actions) == 2
    closed = json.loads((payment.PENDING_DIR.parent / "closed" / path.name).read_text())
    assert closed["state"] == payment.NO_PAYMENT_STATE


# --- D: the txid on disk before the fetch ---

def test_the_found_txid_is_on_disk_before_the_fetch(server, net, monkeypatch):
    outcomes, actions, calls, _, _, _ = server
    made = {}
    _wallet(monkeypatch, server, _kill_after_build(_make(monkeypatch, net, made)),
            _found_after(0, made))
    with pytest.raises(KeyboardInterrupt):
        payment.paid_request("POST", URL)
    path, record = _record()
    assert record.get("txid") is None
    on_disk = []
    real_get = requests.get

    def get(url, **options):
        on_disk.append(json.loads(path.read_text()).get("txid"))
        return real_get(url, **options)

    monkeypatch.setattr(requests, "get", get)
    outcomes.append(OK)
    assert payment.retry_payment(path).status_code == 200
    assert on_disk == [made["txid"]]


# --- D: one lock per record ---

def test_pay_and_retry_payment_at_once_present_once(server, net, monkeypatch):
    outcomes, actions, calls, _, _, _ = server
    made = {}
    _wallet(monkeypatch, server, _kill_after_build(_make(monkeypatch, net, made)),
            _found_after(0, made))
    with pytest.raises(KeyboardInterrupt):
        payment.paid_request("POST", URL)
    path, record = _record()
    with payment._RecordLock(record["request_id"]) as held:   # another run presents it now
        assert held
        with pytest.raises(payment.PaymentError, match="Another run of this helper"):
            payment.retry_payment(path)
        with pytest.raises(payment.PaymentError, match="Another run of this helper"):
            payment.paid_request("POST", URL)
        assert len(calls) == 1 and len(actions) == 1 and net.gets == []
    outcomes.append(OK)
    assert payment.retry_payment(path).status_code == 200      # the one presentation
    # The run that waited reads the record again: closed, nothing written back.
    with pytest.raises(payment.PaymentError, match="has been closed"):
        payment.retry_payment(path)
    assert list(payment.PENDING_DIR.glob("*.json")) == []
    assert len(calls) == 2 and len(actions) == 1


def test_the_lock_is_one_per_record_across_threads(tmp_path, monkeypatch):
    monkeypatch.setattr(payment, "PENDING_DIR", tmp_path / "pending")
    results = []
    gate = threading.Event()

    def hold():
        with payment._RecordLock("r1") as held:
            results.append(held)
            gate.wait(2)

    worker = threading.Thread(target=hold, daemon=True)
    worker.start()
    give_up = real_time.monotonic() + 5
    while not results and real_time.monotonic() < give_up:
        real_time.sleep(0.01)
    with payment._RecordLock("r1") as second:
        results.append(second)
    with payment._RecordLock("r2") as other:
        results.append(other)
    gate.set()
    worker.join()
    with payment._RecordLock("r1") as again:
        results.append(again)
    assert results == [True, False, True, True]


# --- C, D: a wallet that drops the connection at once is unreachable ---

def test_a_wallet_that_drops_the_connection_is_said_unreachable(server, net, monkeypatch, capsys):
    _, actions, calls, _, _, _ = server

    def dropped(now, params):
        raise requests.ConnectionError("connection reset")

    def listing(now, actions):
        raise requests.ConnectionError("connection refused")

    _wallet(monkeypatch, server, dropped, listing)
    real_post = requests.post

    def post(url, **kwargs):
        if url.endswith("/listActions"):     # as requests raises a refused connect
            raise requests.ConnectionError(ConnectionRefusedError(61, "Connection refused"))
        return real_post(url, **kwargs)

    monkeypatch.setattr(requests, "post", post)
    with pytest.raises(payment.PaymentError, match="could not be asked"):
        payment.paid_request("POST", URL)
    err = capsys.readouterr().err
    assert "could not be reached" in err and "Waiting for your wallet" not in err
    assert len(actions) == 1 and len(calls) == 1


# --- D: the public source: no redirect, a size cap, one deadline ---

def test_the_source_redirect_is_not_followed(monkeypatch):
    asked = []

    def get(url, **options):
        asked.append(options)
        return FakeResponse(302, headers={"Location": "http://elsewhere.test/x"})

    monkeypatch.setattr(requests, "get", get)
    assert beef.fetch_beef("ab" * 32, real_time.time() + 30, 0.01) is None
    assert len(asked) == 1 and asked[0]["allow_redirects"] is False


def test_the_source_answer_is_capped(monkeypatch):
    monkeypatch.setattr(beef, "MAX_BEEF_TEXT", 1000)

    def get(url, **options):
        answer = FakeResponse(200)
        answer.text = "00" * 2000
        return answer

    monkeypatch.setattr(requests, "get", get)
    with pytest.raises(beef.BeefError, match="larger than 1000 bytes"):
        beef.fetch_beef("ab" * 32, real_time.time() + 30, 0.01)


def test_the_source_has_one_deadline_for_the_whole_call(monkeypatch):
    release = threading.Event()

    def get(url, **options):
        release.wait(5)                            # a source that trickles past the quote
        return FakeResponse(404)

    monkeypatch.setattr(requests, "get", get)
    start = real_time.monotonic()
    assert beef.fetch_beef("ab" * 32, real_time.time() + 0.3, 0.01) is None
    assert real_time.monotonic() - start < 1.5
    release.set()


def test_a_found_payment_whose_bundle_is_too_large_is_undelivered(server, net, monkeypatch):
    outcomes, actions, calls, _, _, _ = server
    made = {}
    build = _make(monkeypatch, net, made)

    def lost(now, params):
        build(params["outputs"][0]["lockingScript"])
        raise requests.ReadTimeout("lost")

    monkeypatch.setattr(beef, "MAX_BEEF_TEXT", 10)
    _wallet(monkeypatch, server, lost, _found_after(0, made))
    with pytest.raises(payment.PaymentError, match="larger than 10 bytes"):
        payment.paid_request("POST", URL)
    _, record = _record()
    assert record["UNDELIVERED"] and len(calls) == 1 and len(actions) == 1


# --- D: each proof in a bundle computes to one root ---

def _level(entries):
    out = [bytes([len(entries)])]
    for offset, flags, digest in entries:
        out += [bytes([offset]), bytes([flags])] + ([] if flags & 1 else [digest])
    return b"".join(out)


def _bump2(levels) -> bytes:
    return b"\x01" + bytes([len(levels)]) + b"".join(_level(entries) for entries in levels)


def test_a_proof_must_compute_to_one_root():
    a, b, c, d, e = (bytes([n]) * 32 for n in range(1, 6))
    good = _bump2([[(0, 2, a), (1, 0, b)], [(1, 0, c)]])
    assert beef._read_bump(beef._Reader(good))[1] == {a[::-1].hex(), b[::-1].hex()}
    two_roots = _bump2([[(0, 2, a), (1, 0, b), (2, 2, d), (3, 0, e)], [(1, 0, c)]])
    with pytest.raises(beef.BeefError, match="one root"):
        beef._read_bump(beef._Reader(two_roots))
    computed = _bump2([[(0, 2, a), (1, 0, b), (2, 2, d), (3, 0, e)], []])
    beef._read_bump(beef._Reader(computed))                 # the upper node is computed
    missing = _bump2([[(0, 2, a), (1, 0, b)], []])
    with pytest.raises(beef.BeefError, match="lacks a hash"):
        beef._read_bump(beef._Reader(missing))
    duplicate = _bump2([[(0, 2, a), (1, 1, b)]])
    beef._read_bump(beef._Reader(duplicate))
    assert beef._read_bump(beef._Reader(_bump("ab" * 32)[0:]))   # the suite's own proof


def test_retry_payment_closes_a_dead_record_the_wallet_lists_nothing_for(server, net, monkeypatch):
    _, actions, calls, _, now, _ = server

    def killed(now, params):
        raise KeyboardInterrupt

    _wallet(monkeypatch, server, killed, lambda now, a: (0, []))
    with pytest.raises(KeyboardInterrupt):
        payment.paid_request("POST", URL)
    path, _ = _record()
    now[0] += 400                                  # inside the 15 minutes: it waits
    with pytest.raises(payment.PaymentError, match="reject it there; `pay` will not pay"):
        payment.retry_payment(path)
    assert path.exists()
    now[0] += payment.SHEET_GRACE
    with pytest.raises(payment.PaymentError, match="closed \\(no-payment-found\\)"):
        payment.retry_payment(path)
    assert not path.exists() and (payment.PENDING_DIR.parent / "closed" / path.name).exists()
    assert len(actions) == 1 and len(calls) == 1
