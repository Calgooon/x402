"""The two reads of f7ae09d, folded: each fix has a test named for it that
fails on f7ae09d, and each probe the first read kept is a test that passes.

No real wallet or network is touched; the clock is the fixture's.
"""
from __future__ import annotations
import base64
import json
import threading
import time as real_time

import pytest
import requests

import test_payment_retry
from conftest import KEY_A, FakeResponse
from lib import beef, payment
from test_found_payment import OK, _found_after, _make, _payment_bundle, _record, _wallet
from test_payment_retry import URL, server  # noqa: F401  (fixture)


def _killed(now, params):
    raise KeyboardInterrupt                    # the agent's tool killed the helper mid-wait


def _then_pays(monkeypatch, first):
    """createAction: ``first`` once, then a real payment each later call."""
    used = []

    def create(now, params):
        if not used:
            used.append(1)
            return first(now, params)
        txid, bundle, _, _ = _payment_bundle(params["outputs"][0]["lockingScript"])
        monkeypatch.setattr(test_payment_retry, "TXID", txid)
        return FakeResponse(body={"txid": txid, "tx": list(bundle)})
    return create


def _pending(name: str, record: dict):
    payment.PENDING_DIR.mkdir(parents=True, exist_ok=True)
    path = payment.PENDING_DIR / name
    path.write_text(json.dumps(record))
    return path


def _paid_record(now, **members):
    """A record of POST URL with no body, holding a transaction, from this wallet."""
    record = {"request_id": "77" * 16, "url": URL, "method": "POST", "identity_key": KEY_A,
              "server": "https://service.example.test", "satoshis": 5, "txid": "ab" * 32,
              "payment": {"transaction": "AQID"}, "state": "presenting", "expires_at": now - 1,
              "created_at": now - 400, "headers": {}, "body": None,
              "derivationPrefix": "p", "derivationSuffix": "s",
              "locking_script": "76a914" + "22" * 20 + "88ac"}
    record.update(members)
    return record


# --- the first read (review2) ---

def test_review2_fix1_an_unsent_payment_the_wallet_dropped_no_longer_blocks(server, net,
                                                                             monkeypatch):
    """Its probe: the sheet is open (listed unsigned, txid ''), pay is killed, the quote
    ends, the owner rejects (no longer listed): the request is no longer blocked."""
    outcomes, actions, calls, _, now, _ = server
    listed = {"on": True}

    def listing(now, acts):
        if not listed["on"] or not acts:
            return 0, []
        script = acts[0]["outputs"][0]["lockingScript"]
        return 1, [{"txid": "", "status": "unsigned", "outputs": [{"lockingScript": script}]}]

    _wallet(monkeypatch, server, _then_pays(monkeypatch, _killed), listing)
    with pytest.raises(KeyboardInterrupt):
        payment.paid_request("POST", URL)
    now[0] += 400
    with pytest.raises(payment.PaymentError) as stop:       # the sheet is still open: stop
        payment.paid_request("POST", URL)
    words = str(stop.value)
    assert "listed a payment for this request as not yet sent" in words
    assert "payment  " not in words and "This helper has not presented it" in words
    listed["on"] = False                                    # the owner rejected it
    now[0] += 60
    calls.clear()
    outcomes.append(OK)
    assert payment.paid_request("POST", URL).status_code == 200
    assert len(actions) == 2
    states = sorted(json.loads(closed.read_text())["state"]
                    for closed in (payment.PENDING_DIR.parent / "closed").glob("*.json"))
    assert states == ["delivered", payment.NO_PAYMENT_STATE]


def test_review2_fix2_pay_again_buys_while_the_first_is_in_flight(server, net, monkeypatch,
                                                                  capsys):
    """Its probe: the first run is alive (it holds its record's lock)."""
    outcomes, actions, calls, _, now, _ = server
    made = {}
    build = _make(monkeypatch, net, made)

    def killed(now, params):
        build(params["outputs"][0]["lockingScript"])
        raise KeyboardInterrupt

    _wallet(monkeypatch, server, _then_pays(monkeypatch, killed), lambda now, a: (0, []))
    with pytest.raises(KeyboardInterrupt):
        payment.paid_request("POST", URL)
    path, record = _record()
    with payment._RecordLock(record["request_id"]) as held:
        assert held
        with pytest.raises(payment.PaymentError) as plain:
            payment.paid_request("POST", URL)
        assert "Another run of this helper" in str(plain.value)
        assert "add --pay-again" in str(plain.value)
        calls.clear()
        outcomes.append(OK)
        assert payment.paid_request("POST", URL, pay_again=True).status_code == 200
    assert len(actions) == 2
    assert "bought_again_at" not in json.loads(path.read_text())   # never written unlocked


def test_review2_resume_line_says_how_to_buy_again(server, net, monkeypatch, capsys):
    outcomes, actions, calls, _, _, _ = server
    made = {}
    build = _make(monkeypatch, net, made)

    def killed(now, params):
        build(params["outputs"][0]["lockingScript"])
        raise KeyboardInterrupt

    _wallet(monkeypatch, server, killed, _found_after(0, made))
    with pytest.raises(KeyboardInterrupt):
        payment.paid_request("POST", URL)
    outcomes.append(OK)
    assert payment.paid_request("POST", URL).status_code == 200
    err = capsys.readouterr().err
    assert "Resuming payment" in err and "add --pay-again" in err


@pytest.mark.parametrize("k", [8, 10, 11])
def test_review2_proof_cost_is_linear(k):
    """Its probe: a level 0 of 2**k leaves and no upper levels (was 4.5 s at 2,048)."""
    n = 1 << k

    def level(entries):
        out = bytearray()
        out += bytes([len(entries)]) if len(entries) < 0xfd else b"\xfd" + len(entries).to_bytes(2, "little")
        for off, flags, h in entries:
            out += bytes([off]) if off < 0xfd else b"\xfd" + off.to_bytes(2, "little")
            out += bytes([flags]) + (b"" if flags & 1 else h)
        return bytes(out)

    leaves = [(i, 2, i.to_bytes(32, "little")) for i in range(n)]
    data = b"\x01" + bytes([k]) + level(leaves) + b"".join(level([]) for _ in range(k - 1))
    start = real_time.perf_counter()
    reader = beef._Reader(data)
    beef._read_bump(reader)
    assert real_time.perf_counter() - start < 0.5
    assert reader.hashes < 2 * n * (k + 1)


def test_review2_a_proof_over_the_hash_bound_is_a_bad_bundle(monkeypatch):
    assert beef.MAX_PROOF_HASHES == 100_000
    monkeypatch.setattr(beef, "MAX_PROOF_HASHES", 10)
    leaves = b"".join(bytes([i, 2]) + bytes([i]) * 32 for i in range(16))
    data = b"\x01\x04" + bytes([16]) + leaves + b"\x00\x00\x00"
    with pytest.raises(beef.BeefError, match="more than 10 hashes"):
        beef._read_bump(beef._Reader(data))


# --- the second read (neon2) ---

def test_neon_fix1_no_new_payment_for_15_minutes_after_a_call_with_no_answer(server, net,
                                                                             monkeypatch):
    """A killed run, nothing listed: a sheet may be open, so pay waits until 15 minutes
    after the quote's end (it said "nothing" and paid again the moment the quote ended)."""
    outcomes, actions, calls, _, now, _ = server
    _wallet(monkeypatch, server, _then_pays(monkeypatch, _killed), lambda now, a: (0, []))
    with pytest.raises(KeyboardInterrupt):
        payment.paid_request("POST", URL)
    path, record = _record()
    GRACE = 900                                             # 15 minutes
    for at in (1, GRACE - 1):
        now[0] = record["expires_at"] + at
        with pytest.raises(payment.PaymentError) as wait:
            payment.paid_request("POST", URL)
        words = str(wait.value)
        assert "An earlier record for this request" in words
        assert "reject it there; `pay` will not pay for this request again before" in words
        assert payment._when(record["expires_at"] + GRACE) in words
        assert "add --pay-again" in words and len(actions) == 1 and len(calls) == 1
    now[0] = record["expires_at"] + GRACE
    calls.clear()
    outcomes.append(OK)
    assert payment.paid_request("POST", URL).status_code == 200
    assert len(actions) == 2


@pytest.mark.parametrize("imported", [False, True])
def test_neon_fix2_a_saved_refund_does_not_block(server, net, monkeypatch, imported):
    outcomes, actions, calls, _, now, _ = server
    _pending("ab" * 32 + ".json", _paid_record(
        now[0], sends=1, refund_imported=imported,
        response={"status": 200, "headers": {}, "body": base64.b64encode(b"{}").decode()}))
    outcomes.append(OK)
    assert payment.paid_request("POST", URL).status_code == 200
    assert len(actions) == 1                                # a new purchase, not blocked


def test_neon_fix3_two_runs_started_together_make_one_payment(server, net, monkeypatch):
    """The order is fixed by events, never by time: the first run stops mid-quote
    holding the request's lock; the second finds that lock held and only then lets
    the first go on, and waits for it; the first writes its record and reaches the
    wallet; the second, given the lock, finds the record in flight and pays nothing."""
    outcomes, actions, calls, _, now, _ = server
    quoted, go_on = threading.Event(), threading.Event()
    at_wallet, approve = threading.Event(), threading.Event()
    real_request = requests.request
    real_acquire = payment._RecordLock.acquire

    def request(*args, **kwargs):
        if threading.current_thread().name == "first" and not quoted.is_set():
            quoted.set()
            assert go_on.wait(10)                           # the first run, mid-quote
        return real_request(*args, **kwargs)

    def acquire(lock, wait=0):
        if wait and threading.current_thread() is threading.main_thread():
            assert not real_acquire(lock)                   # the second run: the first holds it
            go_on.set()                                     # the first goes on while the second waits
        return real_acquire(lock, wait)

    monkeypatch.setattr(requests, "request", request)
    monkeypatch.setattr(payment._RecordLock, "acquire", acquire)

    def create(now, params):
        at_wallet.set()
        assert approve.wait(10)                             # the first run, at the wallet
        txid, bundle, _, _ = _payment_bundle(params["outputs"][0]["lockingScript"])
        monkeypatch.setattr(test_payment_retry, "TXID", txid)
        return FakeResponse(body={"txid": txid, "tx": list(bundle)})

    _wallet(monkeypatch, server, create, lambda now, a: (0, []))
    outcomes.append(OK)
    result = {}
    first = threading.Thread(name="first", daemon=True, target=lambda: result.update(
        status=payment.paid_request("POST", URL).status_code))
    first.start()
    assert quoted.wait(10)
    with pytest.raises(payment.PaymentError, match="Another run of this helper is working"):
        payment.paid_request("POST", URL)                    # started in the same second
    assert at_wallet.wait(10)                               # the first's one createAction
    assert len(actions) == 1 and len(calls) == 1            # the second asked for nothing
    approve.set()
    first.join(10)
    assert result == {"status": 200} and len(actions) == 1


def test_neon_fix4_pay_again_buys_while_an_undelivered_quote_is_open(server, net, monkeypatch):
    outcomes, actions, calls, _, now, _ = server
    made = {}
    build = _make(monkeypatch, net, made)

    def lost(now, params):
        build(params["outputs"][0]["lockingScript"])
        raise requests.ReadTimeout("lost")

    monkeypatch.setattr(beef, "MAX_BEEF_TEXT", 10)          # the source's bundle is refused
    _wallet(monkeypatch, server, _then_pays(monkeypatch, lost), _found_after(0, made))
    with pytest.raises(payment.PaymentError, match="larger than 10 bytes"):
        payment.paid_request("POST", URL)
    path, record = _record()
    assert record["UNDELIVERED"] and payment._window_open(record)
    assert str(path) not in payment.open_records_notice()
    with pytest.raises(payment.PaymentError) as stop:
        payment.paid_request("POST", URL)
    assert record["UNDELIVERED"] in str(stop.value) and len(actions) == 1
    calls.clear()
    outcomes.append(OK)
    assert payment.paid_request("POST", URL, pay_again=True).status_code == 200
    assert len(actions) == 2


# --- item 3 of the brief ---

def test_a_sent_payment_whose_outcome_is_unknown_says_the_door_may_have_taken_it(server, net,
                                                                                 monkeypatch):
    outcomes, actions, calls, _, now, _ = server
    _pending("ab" * 32 + ".json", _paid_record(now[0], sends=1))    # killed mid-send
    with pytest.raises(payment.PaymentError) as stop:
        payment.paid_request("POST", URL)
    words = str(stop.value)
    assert "This helper presented it to service.example.test once" in words
    assert "did not present it" not in words
    assert len(actions) == 0 and len(calls) == 0


def _killed_mid_send(now):
    raise KeyboardInterrupt                    # killed while the paid send is out


def test_a_pay_killed_mid_send_leaves_a_record_that_says_the_door_may_have_taken_it(
        server, net, monkeypatch):
    outcomes, actions, calls, _, now, _ = server
    outcomes.append(_killed_mid_send)
    with pytest.raises(KeyboardInterrupt):
        payment.paid_request("POST", URL)
    assert len(calls) == 2                                  # the quote and the paid send
    path, record = _record()
    assert record["sends"] == 1                             # on disk before the send started
    now[0] = record["expires_at"] + 1
    with pytest.raises(payment.PaymentError) as stop:
        payment.paid_request("POST", URL)
    words = str(stop.value)
    assert "This helper presented it to service.example.test once" in words
    assert "has not presented it" not in words
    assert len(actions) == 1 and len(calls) == 2


def test_a_pay_killed_before_the_send_is_saved_leaves_a_record_that_says_never_sent(
        server, net, monkeypatch):
    outcomes, actions, calls, _, now, _ = server
    real_save = payment._save_or_name

    def killed_at_the_save(record, path):
        if record.get("sends"):
            raise KeyboardInterrupt                         # killed before the send is on disk
        return real_save(record, path)

    monkeypatch.setattr(payment, "_save_or_name", killed_at_the_save)
    outcomes.append(OK)
    with pytest.raises(KeyboardInterrupt):
        payment.paid_request("POST", URL)
    assert len(calls) == 1 and outcomes == [OK]             # the quote only: nothing sent
    monkeypatch.setattr(payment, "_save_or_name", real_save)
    path, record = _record()
    assert record.get("sends", 0) == 0
    now[0] = record["expires_at"] + 1
    with pytest.raises(payment.PaymentError) as stop:
        payment.paid_request("POST", URL)
    words = str(stop.value)
    assert "This helper has not presented it to service.example.test" in words
    assert "presented it to service.example.test once" not in words
    assert len(actions) == 1 and len(calls) == 1


def test_a_send_whose_record_cannot_be_written_is_not_sent(server, net, monkeypatch):
    outcomes, actions, calls, _, now, _ = server
    real_save = payment._save_or_name
    monkeypatch.setattr(payment, "_save_or_name", lambda record, path: (
        " (the record could not be written)" if record.get("sends") else real_save(record, path)))
    outcomes.append(OK)
    with pytest.raises(payment.PaymentError, match="Nothing was presented on this try") as stop:
        payment.paid_request("POST", URL)
    assert "retry-payment" in str(stop.value)
    assert len(calls) == 1 and len(actions) == 1 and outcomes == [OK]
    assert _record()[1].get("sends", 0) == 0


def test_the_notice_skips_bought_again_and_undelivered_records(server):
    _, _, _, _, now, _ = server
    base = {"state": "wallet-answer-lost", "url": "https://other.test/x", "satoshis": 3,
            "server": "https://other.test", "expires_at": now[0] - 86400}
    listed = _pending("a.json", dict(base))
    bought = _pending("b.json", dict(base, bought_again_at=now[0]))
    told = _pending("c.json", dict(base, UNDELIVERED="told", wallet_answer="found",
                                   txid="ab" * 32, wallet_status="unproven"))
    told_open = _pending("d.json", dict(base, UNDELIVERED="told", expires_at=now[0] + 100))
    notice = payment.open_records_notice()
    assert str(listed) in notice
    for hidden in (bought, told, told_open):
        assert str(hidden) not in notice


def test_a_body_rebuilt_in_another_key_order_is_the_same_request(server, net, monkeypatch,
                                                                 capsys):
    outcomes, actions, calls, _, _, _ = server
    made = {}
    build = _make(monkeypatch, net, made)

    def killed(now, params):
        build(params["outputs"][0]["lockingScript"])
        raise KeyboardInterrupt

    _wallet(monkeypatch, server, killed, _found_after(0, made))
    with pytest.raises(KeyboardInterrupt):
        payment.paid_request("POST", URL, body='{"a": 1, "b": {"c": [2, {"e": 1, "d": 0}]}}')
    _, record = _record()
    assert base64.b64decode(record["body"]) == b'{"a":1,"b":{"c":[2,{"e":1,"d":0}]}}'
    outcomes.append(OK)
    response = payment.paid_request("POST", URL, body='{"b": {"c": [2, {"d": 0, "e": 1}]}, "a": 1}')
    assert response.status_code == 200 and len(actions) == 1
    assert "Resuming payment" in capsys.readouterr().err
    # The bytes sent are the first run's, untouched.
    assert calls[-1][1] == b'{"a":1,"b":{"c":[2,{"e":1,"d":0}]}}'


def test_another_file_of_the_same_size_is_another_request(tmp_path, monkeypatch):
    from lib import upload
    seen = []

    def paid(method, url, body=None, pay_again=False, request_tag=None, upload=None,
             max_sats=None):
        seen.append(payment.request_key(method, url, payment.request_digest(body, request_tag)))
        raise payment.PaymentError("stop here")

    monkeypatch.setattr(upload, "paid_request", paid)
    monkeypatch.setattr(upload.registry, "resolve", lambda server: "https://storage.test")
    for name, data in (("a.txt", b"one"), ("b.txt", b"two"), ("c.txt", b"one")):
        (tmp_path / name).write_bytes(data)
        with pytest.raises(upload.UploadError):
            upload.do_upload(str(tmp_path / name), "bsv-storage")
    assert seen[0] != seen[1] and seen[0] == seen[2]


def test_an_unreachable_wallet_is_not_waited_on_after_the_quote(server, net, monkeypatch):
    """A call whose connection was never made leaves no sheet: no 15-minute wait."""
    from urllib3.exceptions import MaxRetryError, NewConnectionError
    outcomes, actions, calls, _, now, _ = server

    def refused(now, params):
        raise requests.ConnectionError(MaxRetryError(None, "/createAction",
                                                     NewConnectionError(None, "refused")))

    _wallet(monkeypatch, server, _then_pays(monkeypatch, refused), lambda now, a: (0, []))
    with pytest.raises(payment.PaymentError):
        payment.paid_request("POST", URL)
    path, record = _record()
    assert record["wallet_call"] == "unreachable"
    now[0] = record["expires_at"] + 1
    calls.clear()
    outcomes.append(OK)
    assert payment.paid_request("POST", URL).status_code == 200
    assert len(actions) == 2


def test_a_dropped_connection_is_no_answer():
    from lib import metanet
    assert not metanet._never_connected(requests.ConnectionError("connection reset"))
    assert metanet._never_connected(requests.ConnectTimeout("connect timed out"))


# --- the two reads of d438bdb ---

def _failed_listing(now, acts):
    """The wallet lists the request's action as failed (no txid): it made nothing."""
    if not acts:
        return 0, []
    script = acts[0]["outputs"][0]["lockingScript"]
    return 1, [{"txid": "", "status": "failed", "outputs": [{"lockingScript": script}]}]


def test_neon3_fix1_a_refusal_the_wallet_lists_as_failed_is_closed_as_refused(server, net,
                                                                              monkeypatch):
    outcomes, actions, calls, _, now, _ = server

    def refuse(now, params):
        return FakeResponse(400, {"message": "the owner said no"})

    _wallet(monkeypatch, server, _then_pays(monkeypatch, refuse), _failed_listing)
    with pytest.raises(payment.PaymentError) as stop:
        payment.paid_request("POST", URL)
    words = str(stop.value)
    assert "answered that it refused to make the payment" in words
    assert "answered with payment" not in words
    assert list(payment.PENDING_DIR.glob("*.json")) == []
    [closed] = list((payment.PENDING_DIR.parent / "closed").glob("*.json"))
    assert json.loads(closed.read_text())["state"] == "wallet-refused"
    calls.clear()
    outcomes.append(OK)
    assert payment.paid_request("POST", URL).status_code == 200
    assert len(actions) == 2


def test_neon3_fix1_a_lost_answer_listed_only_as_failed_is_not_a_payment_made(server, net,
                                                                              monkeypatch):
    outcomes, actions, calls, _, now, _ = server

    def lost(now, params):
        raise requests.ReadTimeout("lost")

    _wallet(monkeypatch, server, lost, _failed_listing)
    with pytest.raises(payment.PaymentError) as stop:
        payment.paid_request("POST", URL)
    assert "made payment" not in str(stop.value)
    [path] = list(payment.PENDING_DIR.glob("*.json"))
    record = json.loads(path.read_text())
    assert record["wallet_answer"] != "found" and "wallet_status" not in record
    assert len(actions) == 1 and len(calls) == 1


@pytest.mark.parametrize("later", ["failed", "unsigned"])
def test_an_earlier_sent_finding_is_kept_whatever_a_later_listing_shows(monkeypatch, later):
    """A sent payment's coins are spent and the door may hold it: a later listing
    of the same script that shows it failed or held does not make it unpaid."""
    record = {"locking_script": "76a914" + "22" * 20 + "88ac", "wallet_answer": "found",
              "wallet_status": "unproven", "txid": "ab" * 32}
    monkeypatch.setattr(payment, "scan_actions_paying",
                        lambda *a, **k: ([{"txid": "", "status": later}], 1, 1))
    payment._ask_wallet(dict(record))
    for read in (payment._ask_wallet, payment._lists_now):
        after = dict(record)
        read(after)
        assert (after["wallet_answer"], after["wallet_status"], after["txid"]) == (
            "found", "unproven", "ab" * 32)
    assert payment._lists_now(dict(record)) == (
        payment.LISTS_NOTHING if later == "failed" else payment.LISTS_UNSENT)


def test_review3_fix1_a_payment_presented_after_undelivered_answers_by_what_was_sent(
        server, net, monkeypatch):
    """Lost answer; the explorer's answer refused inside the quote (UNDELIVERED);
    retry-payment by hand; the explorer answers; the send is killed.  No save
    ever holds UNDELIVERED with a transaction; the record answers RESUME while
    the quote is open and the sent-unsettled sentence after it."""
    outcomes, actions, calls, _, now, _ = server
    made = {}
    build = _make(monkeypatch, net, made)
    real_save = payment._save_pending

    def save(record, *args, **kwargs):
        assert not ("UNDELIVERED" in record and "payment" in record), record
        return real_save(record, *args, **kwargs)

    monkeypatch.setattr(payment, "_save_pending", save)

    def lost(now, params):
        build(params["outputs"][0]["lockingScript"])
        raise requests.ReadTimeout("lost")

    limit = beef.MAX_BEEF_TEXT
    monkeypatch.setattr(beef, "MAX_BEEF_TEXT", 10)          # the explorer's answer refused
    _wallet(monkeypatch, server, _then_pays(monkeypatch, lost), _found_after(0, made))
    with pytest.raises(payment.PaymentError, match="did not present it"):
        payment.paid_request("POST", URL)
    [path] = list(payment.PENDING_DIR.glob("*.json"))
    assert json.loads(path.read_text())["UNDELIVERED"]
    monkeypatch.setattr(beef, "MAX_BEEF_TEXT", limit)       # the explorer answers this time

    def killed(now):
        raise KeyboardInterrupt                             # the run is killed mid-send
    outcomes.append(killed)
    with pytest.raises(KeyboardInterrupt):
        payment.retry_payment(path)
    paid = payment.PENDING_DIR / f"{made['txid']}.json"
    record = json.loads(paid.read_text())
    assert "payment" in record and record["state"] == "presenting" and not path.exists()
    assert "UNDELIVERED" not in record and "recovery_message" not in record
    assert payment.earlier_answer(record, now[0], lambda: None) == (payment.RESUME, "open")
    sent = dict(record, sends=1)                            # the send counted, as the reads wrote it
    late = payment.earlier_answer(sent, record["expires_at"] + 1, lambda: None)
    assert late == (payment.STOP, "sent-unsettled")
    words = payment._stop_sentence(sent, paid)
    assert "This helper presented it to service.example.test once" in words
    assert "did not present it" not in words
    # The next pay, inside the quote, presents the same payment again: served, one payment.
    outcomes.append(OK)
    assert payment.paid_request("POST", URL).status_code == 200
    assert len(actions) == 1
