"""1.1.13: a record is found by the request, or the action, itself.

`retry-payment` takes a record's path, or in its place what `pay` takes (the request) or what
`execute-action` takes (the action's JSON), and goes on with that request's own record,
wherever it now is.  It makes no payment and asks the wallet for no transaction, whatever it
is given.  A record's path is followed when the record has moved.  Every closed record holds
two digests: one ties it to its wallet, one to its wallet and its request together.  The
wallet's key and the request's digest stay beside them in a record closed as served with no
copy kept, and in an `upload`'s until its result is given; no other closed record holds them.

The same faked door and wallet as tests/test_payment_status.py.  No socket is reached.
"""
from __future__ import annotations

import hashlib
import json

import cli
import pytest
import requests

import test_payment_status
from conftest import KEY_A, KEY_B
from lib import metanet, payment, registry
from test_action_and_kept_copy import (ACTION, LATE, NO_SEND, SECOND, WAS_SENT, Asked, _disk,
                                       _execute, _files, asked)  # noqa: F401  (the fixture)
from test_paid_upload_unfinished import ENTRIES, _paid, _run, storage  # noqa: F401
from test_payment_status import (KEPT, RECEIPT, SERVED, SERVER, TXID, URL,
                                 answer, door)  # noqa: F401  (the fixture)
from test_served_and_given import BODY, PAY, REPLAYED

REQUEST = PAY[1:]
OTHER_BODY = '{"input": "other"}'
OTHER = ["POST", URL, OTHER_BODY]
NO_RECORD = "This wallet has no record of this request here"


def _retry(monkeypatch, capsys, entry, *argv):
    return _run(monkeypatch, capsys, entry, "retry-payment", *argv)


def _buy(door, monkeypatch, capsys, request, txid, body, *flags):  # noqa: F811
    """``request`` paid with ``txid`` and served with ``body``, a minute after the last."""
    door.now[0] += 60
    door.quotes, door.txids = 1, [txid]
    door.paid.append(answer(200, body))
    code, out, _ = _run(monkeypatch, capsys, "helpers", "pay", *request, *flags)
    assert code == 0
    return out


def _asks_about(door, monkeypatch, txid, body):  # noqa: F811
    """The door keeps ``body`` for the payment ``txid``; the status route of any other fails."""
    monkeypatch.setattr(test_payment_status, "ROUTE", f"{SERVER}/payments/{txid}")
    door.status.append(answer(200, {"txid": txid, "state": "served", "kept_at": 1,
                                    "answer": {"status": 200, "body": body}}))


# --- the request's own record -------------------------------------------------------------------

@ENTRIES
@pytest.mark.parametrize("which", ["the first", "the second"])
def test_of_two_requests_to_one_address_each_gets_its_own_answer(
        door, monkeypatch, capsys, entry, which):  # noqa: F811
    _buy(door, monkeypatch, capsys, REQUEST, TXID, {"answer": "one"})
    _buy(door, monkeypatch, capsys, OTHER, SECOND, {"answer": "two"})
    request, txid, body = ((REQUEST, TXID, {"answer": "one"}) if which == "the first" else
                           (OTHER, SECOND, {"answer": "two"}))
    _asks_about(door, monkeypatch, txid, body)
    disk, presented = _disk(), len(door.payments_presented())
    code, out, said = _retry(monkeypatch, capsys, entry, *request)
    assert code == 0 and out["payment"]["txid"] == txid, said
    assert (json.loads(out["body"]) if entry == "helpers" else out)["answer"] == body["answer"]
    assert len(door.actions) == 2 and len(door.payments_presented()) == presented
    assert _disk() == disk


@ENTRIES
def test_an_open_payment_is_gone_on_with(door, monkeypatch, capsys, entry):  # noqa: F811
    door.paid.extend([requests.ConnectionError("lost")] * 10)
    door.manifest = {}
    assert _run(monkeypatch, capsys, entry, *PAY)[0] == 1
    [path] = payment.PENDING_DIR.glob("*.json")
    door.now[0] = json.loads(path.read_text())["created_at"] + 60
    door.paid[:] = [answer(200, KEPT)]
    # The same JSON body in another order and spacing is the same request, as for `pay`.
    code, out, _ = _retry(monkeypatch, capsys, entry, "post", URL, '{ "input" : "hello" }')
    assert code == 0 and out["payment"]["recovered"] == "presented_again"
    assert len(door.actions) == 1 and len(set(door.payments_presented())) == 1


@ENTRIES
@pytest.mark.parametrize("ends", ["open", "delivered", "refused"])
def test_the_request_does_what_its_record_s_path_does(
        door, monkeypatch, capsys, entry, ends):  # noqa: F811
    if ends == "refused":
        Asked(monkeypatch).how = {"error": "User denied the request"}
    door.paid.append(answer(200, KEPT) if ends == "delivered" else answer(402, {"code": "NO"}))
    _run(monkeypatch, capsys, entry, *PAY)
    [path] = [f for folder in ("pending", "closed")
              for f in (payment.PENDING_DIR.parent / folder).glob("*.json")]
    disk, seen = _disk(), []
    for argv in ([str(path)], REQUEST):
        door.now[0] = 1000 + 400
        door.status[:] = [answer(200, SERVED)] if ends == "delivered" else []
        door.manifest = {"capabilities": {"paymentStatus": "/payments/{txid}"}
                         if ends == "delivered" else {}}
        for file, content in disk.items():
            open(file, "wb").write(content)
        seen.append(_retry(monkeypatch, capsys, entry, *argv))
    assert seen[0] == seen[1] and str(path) in seen[0][2]


@ENTRIES
@pytest.mark.parametrize("request_", [REQUEST, REQUEST[:2], [*REQUEST, "--pay-again"]],
                         ids=["a body", "no body", "--pay-again"])
def test_a_request_with_no_record_is_said_in_one_line(
        door, net, monkeypatch, capsys, entry, request_):  # noqa: F811
    code, out, said = _retry(monkeypatch, capsys, entry, *request_)
    line = out["message"] if entry == "helpers" else said.strip()
    assert code == 1 and "\n" not in line and NO_RECORD in line
    assert "knows of no payment made for it from this wallet on this machine" in line
    assert "30 days" in line
    assert net.wallet_calls == [] and door.actions == [] and door.requests == []


def test_another_request_s_record_is_not_this_one_s(door, net, monkeypatch, capsys):  # noqa: F811
    _buy(door, monkeypatch, capsys, REQUEST, TXID, KEPT)
    calls, asked_for = len(net.wallet_calls), len(door.requests)
    for request in (OTHER, REQUEST[:2], ["PUT", *REQUEST[1:]], ["POST", URL + "?a=1", BODY]):
        code, out, _ = _retry(monkeypatch, capsys, "helpers", *request)
        assert code == 1 and NO_RECORD in out["message"] and TXID not in out["message"]
    assert len(net.wallet_calls) == calls and len(door.requests) == asked_for
    assert len(door.actions) == 1


@ENTRIES
def test_of_a_request_bought_twice_the_newest_is_taken_and_each_is_named(
        door, monkeypatch, capsys, entry):  # noqa: F811
    _buy(door, monkeypatch, capsys, REQUEST, SECOND, {"answer": "one"})
    _buy(door, monkeypatch, capsys, REQUEST, TXID, {"answer": "two"}, "--pay-again")
    _asks_about(door, monkeypatch, TXID, {"answer": "two"})
    code, out, said = _retry(monkeypatch, capsys, entry, *REQUEST)
    assert code == 0 and out["payment"]["txid"] == TXID and len(door.actions) == 2
    closed = payment.PENDING_DIR.parent / "closed"
    [line] = [each for each in said.splitlines() if "2 records here" in each]
    assert line.index(str(closed / f"{TXID}.json")) < line.index(str(closed / f"{SECOND}.json"))


@ENTRIES
@pytest.mark.parametrize("how", ["no digest", "cannot be read"])
def test_a_record_that_does_not_say_its_request_is_not_said_to_be_none(
        door, monkeypatch, capsys, entry, how):  # noqa: F811
    _buy(door, monkeypatch, capsys, REQUEST, TXID, KEPT)
    path = payment.PENDING_DIR.parent / "closed" / f"{TXID}.json"
    record = json.loads(path.read_text())
    del record["request_tie"], record["wallet_tie"]         # as 1.1.12 closed it
    path.write_text(json.dumps(record) if how == "no digest" else "{")
    code, _, said = _retry(monkeypatch, capsys, entry, *REQUEST)
    assert code == 1 and "cannot say whether" in said and "knows of no payment" not in said
    assert "1 of the records here" in said and TXID not in said


def test_an_upload_s_record_is_not_said_to_be_none(
        door, storage, monkeypatch, capsys):  # noqa: F811
    door.paid.append(_paid())
    assert _run(monkeypatch, capsys, "helpers", *storage.argv)[0] == 0
    code, out, _ = _retry(monkeypatch, capsys, "helpers", "POST", SERVER + "/upload",
                          '{"fileSize":5,"retentionPeriod":60}')
    assert code == 1 and "cannot say whether" in out["message"] and len(door.actions) == 1


WALLETS = {KEY_A: "http://localhost:3321", KEY_B: "http://localhost:3322"}


@ENTRIES
@pytest.mark.parametrize("ends", ["closed", "open"])
def test_a_request_paid_from_another_wallet_is_not_read_out(
        door, monkeypatch, capsys, use_wallet, entry, ends):  # noqa: F811
    if ends == "closed":
        _buy(door, monkeypatch, capsys, REQUEST, TXID, KEPT)
    else:
        door.paid.append(answer(402, {"code": "NO"}))
        _run(monkeypatch, capsys, "helpers", *PAY)
    disk, asked_for = _disk(), len(door.requests)
    use_wallet(WALLETS[KEY_B])
    code, out, said = _retry(monkeypatch, capsys, entry, *REQUEST)
    line = out["message"] if entry == "helpers" else said
    assert code == 1 and NO_RECORD in line and "from another wallet" in line
    assert TXID not in said and KEY_A not in said and KEY_B not in said
    assert len(door.actions) == 1 and len(door.requests) == asked_for and _disk() == disk


@ENTRIES
@pytest.mark.parametrize("newer", [KEY_A, KEY_B], ids=["the first wallet", "the second wallet"])
def test_two_wallets_that_bought_the_same_request_each_get_their_own_answer(
        door, monkeypatch, capsys, use_wallet, entry, newer):  # noqa: F811
    bought = {KEY_A: (TXID, {"answer": "one"}), KEY_B: (SECOND, {"answer": "two"})}
    for key in sorted(bought, key=lambda key: key == newer):
        use_wallet(WALLETS[key])
        _buy(door, monkeypatch, capsys, REQUEST, *bought[key])
    for key, (txid, body) in bought.items():
        use_wallet(WALLETS[key])
        _asks_about(door, monkeypatch, txid, body)
        code, out, said = _retry(monkeypatch, capsys, entry, *REQUEST)
        assert code == 0 and out["payment"]["txid"] == txid, said
        assert (json.loads(out["body"]) if entry == "helpers" else out)["answer"] == body["answer"]
        assert "2 records here" not in said and len(door.actions) == 2


# --- what a closed record holds of the wallet and the request --------------------------------------

def _tie(identity, request_id, body, url=URL):
    """The digest of the wallet and the request, as the README says it is made."""
    digest = hashlib.sha256(body.encode()).hexdigest()
    path = url[len(SERVER):]
    return hashlib.sha256(json.dumps([identity, request_id, "https", SERVER[len("https://"):], 443,
                                      "POST", path, "", digest]).encode()).hexdigest()


def _bodies(*bodies):
    """Every digest of these bodies alone."""
    return {each for body in bodies for each in (
        hashlib.sha256(body.encode()).hexdigest(), payment.request_digest(body))}


@pytest.mark.parametrize("ends", ["delivered", "refunded", "not credited", "refused"])
def test_a_closed_record_holds_no_wallet_key_and_no_digest_of_the_body_alone(
        door, monkeypatch, capsys, ends):  # noqa: F811
    if ends == "refused":
        Asked(monkeypatch).how = {"error": "User denied the request"}
    door.paid.append({"refunded": answer(500, {"code": "NO", "refund": RECEIPT}),
                      "not credited": REPLAYED}.get(ends, answer(200, KEPT)))
    door.status.append(answer(200, {"txid": TXID, "state": "not_credited", "detail": "no"}))
    body = '{"pin":"0421"}'
    _run(monkeypatch, capsys, "helpers", "pay", "POST", URL, '{ "pin": "0421" }')
    [path] = (payment.PENDING_DIR.parent / "closed").glob("*.json")
    text, record = path.read_text(), json.loads(path.read_text())
    assert KEY_A not in text and "identity_key" not in record and "0421" not in text
    assert not [digest for digest in _bodies(body, '{ "pin": "0421" }') if digest in text]
    assert record["request_tie"] == _tie(KEY_A, record["request_id"], body)
    assert record["wallet_tie"] == hashlib.sha256(json.dumps(
        [KEY_A, record["request_id"]]).encode()).hexdigest()


# An earlier version of this helper reads these.
EARLIER_READS = {"identity_key": KEY_A, "method": "POST", "created_at": 1000.0, "satoshis": 5}
A_REQUEST = dict(
    EARLIER_READS, url=URL,
    request_sha256="402397da9d5fb35c9dd2bde9646e07b821eb8c53bac5362303a0e52a925c9caf")
AN_UPLOAD = dict(
    EARLIER_READS, url=SERVER + "/upload",
    request_sha256="2b448f431849d4fbe59e15305fd9949051382aa86c82dfc56e53906b9322f757")
NOT_KEPT = answer(200, {"txid": TXID, "state": "served", "answer_kept": False})
# Each kind of record: the paid answers, the status route's, and what the record holds.
HOLDS_THE_KEY = {
    "served, no copy kept": (
        [REPLAYED], [NOT_KEPT], dict(A_REQUEST, state="served-not-kept", txid=TXID)),
    "an upload whose file is not stored": (
        [_paid()], [], dict(AN_UPLOAD, state="delivered", txid=TXID)),
    "an upload whose result is not given": (
        [_paid()], [], dict(AN_UPLOAD, state="delivered", txid=TXID)),
    "an upload whose answer named no place": (
        [answer(200, {"status": "success"})], [], dict(AN_UPLOAD, state="delivered", txid=TXID)),
    "an upload served, no copy kept": (
        [REPLAYED], [NOT_KEPT], dict(AN_UPLOAD, state="served-not-kept", txid=TXID)),
    "an upload refunded": ([answer(500, {"code": "NO", "refund": RECEIPT})], [],
                           dict(AN_UPLOAD, state="refunded", txid=TXID)),
    "an upload the wallet refused": ([], [], dict(AN_UPLOAD, state="wallet-refused")),
}


@pytest.mark.parametrize("kind", HOLDS_THE_KEY)
def test_a_closed_record_an_earlier_version_reads_holds_what_it_reads(
        door, monkeypatch, capsys, request, kind):  # noqa: F811
    paid, status, holds = HOLDS_THE_KEY[kind]
    argv = PAY
    if "upload" in kind:
        storage = request.getfixturevalue("storage")            # noqa: F811
        argv = storage.argv
        if kind == "an upload whose result is not given":
            storage.gets[test_payment_status.MANIFEST] = KeyboardInterrupt()
        storage.outcomes.append(200 if storage.gets else 500)
    if kind == "an upload the wallet refused":
        Asked(monkeypatch).how = {"error": "User denied the request"}
    door.paid.extend(paid)
    door.status.extend(status)
    _run(monkeypatch, capsys, "helpers", *argv)
    [path] = (payment.PENDING_DIR.parent / "closed").glob("*.json")
    record = json.loads(path.read_text())
    assert {name: record.get(name) for name in holds} == holds
    assert ("upload" in record) == ("upload" in kind)
    assert record["wallet_tie"] and record["request_tie"]       # what this version reads


def test_an_upload_s_record_drops_both_digests_once_its_result_is_given(
        door, storage, monkeypatch, capsys):  # noqa: F811
    door.paid.append(_paid())
    storage.outcomes.append(500)
    assert _run(monkeypatch, capsys, "helpers", *storage.argv)[0] == 1
    [path] = (payment.PENDING_DIR.parent / "closed").glob("*.json")
    assert {"wallet_tie", "request_tie"} <= set(json.loads(path.read_text()))
    # The same upload finds it: the file goes to the place already paid for.
    assert _run(monkeypatch, capsys, "helpers", *storage.argv)[0] == 0 and len(door.actions) == 1
    text = path.read_text()
    assert "given_at" in json.loads(text)["upload"] and KEY_A not in text
    assert not {"wallet_tie", "request_tie", "identity_key", "request_sha256"} & set(
        json.loads(text))


def test_two_purchases_of_one_request_carry_no_digest_in_common(door, monkeypatch, capsys):  # noqa: F811
    _buy(door, monkeypatch, capsys, REQUEST, TXID, KEPT)
    _buy(door, monkeypatch, capsys, REQUEST, SECOND, KEPT)
    ties = {json.loads(path.read_text())[tie] for tie in ("wallet_tie", "request_tie") for path
            in (payment.PENDING_DIR.parent / "closed").glob("*.json")}
    assert len(ties) == 4


@ENTRIES
@pytest.mark.parametrize("before", [False, True], ids=["the digest", "the key itself"])
def test_another_wallet_s_closed_record_is_not_read_out_by_its_path(
        door, monkeypatch, capsys, use_wallet, entry, before):  # noqa: F811
    _buy(door, monkeypatch, capsys, REQUEST, TXID, KEPT)
    path = payment.PENDING_DIR.parent / "closed" / f"{TXID}.json"
    if before:
        _as_before(path)
    asked_for = len(door.requests)
    use_wallet(WALLETS[KEY_B])
    for command in ("retry-payment", "import-refund") if entry == "helpers" else ("retry-payment",):
        code, _, said = _run(monkeypatch, capsys, entry, command, str(path))
        assert code == 1 and "Use the wallet identity that created this payment" in said
        assert TXID not in said and KEY_A not in said and len(door.requests) == asked_for


def _as_before(path, identity=KEY_A):
    """A closed record that names its wallet's key and its body's digest, as earlier
    versions wrote some."""
    record = json.loads(path.read_text())
    del record["request_tie"], record["wallet_tie"]
    path.write_text(json.dumps(dict(record, identity_key=identity,
                                    request_sha256=payment.request_digest(BODY))))


def test_a_record_closed_with_the_key_itself_is_found_by_its_own_wallet_only(
        door, monkeypatch, capsys, use_wallet):  # noqa: F811
    _buy(door, monkeypatch, capsys, REQUEST, TXID, KEPT)
    _as_before(payment.PENDING_DIR.parent / "closed" / f"{TXID}.json")
    _asks_about(door, monkeypatch, TXID, KEPT)
    code, out, _ = _retry(monkeypatch, capsys, "helpers", *REQUEST)
    assert code == 0 and out["payment"]["txid"] == TXID
    use_wallet(WALLETS[KEY_B])
    code, out, said = _retry(monkeypatch, capsys, "helpers", *REQUEST)
    assert code == 1 and NO_RECORD in out["message"] and TXID not in said


@pytest.mark.parametrize("before", [False, True], ids=["the digest", "the key itself"])
def test_a_request_served_with_no_copy_kept_is_still_a_stop_for_its_own_wallet_only(
        door, monkeypatch, capsys, use_wallet, before):  # noqa: F811
    door.paid.append(REPLAYED)
    door.status.append(answer(200, {"txid": TXID, "state": "served", "answer_kept": False}))
    assert _run(monkeypatch, capsys, "helpers", *PAY)[0] == 1
    if before:
        _as_before(payment.PENDING_DIR.parent / "closed" / f"{TXID}.json")
    code, out, _ = _run(monkeypatch, capsys, "helpers", *PAY)
    assert code == 1 and "--pay-again" in out["message"] and len(door.actions) == 1
    use_wallet(WALLETS[KEY_B])
    _buy(door, monkeypatch, capsys, REQUEST, SECOND, KEPT)
    assert len(door.actions) == 2


@ENTRIES
def test_a_name_from_the_registry_is_the_same_request(
        door, monkeypatch, capsys, entry):  # noqa: F811
    _buy(door, monkeypatch, capsys, REQUEST, TXID, KEPT)
    monkeypatch.setattr(registry, "_get_registry", lambda: {
        "agents": [{"name": "writer", "url": SERVER}]})
    _asks_about(door, monkeypatch, TXID, KEPT)
    code, out, _ = _retry(monkeypatch, capsys, entry, "POST", "Writer" + URL[len(SERVER):], BODY)
    assert code == 0 and out["payment"]["txid"] == TXID


@ENTRIES
def test_a_multipart_form_is_named_beside_a_request_too(
        door, monkeypatch, capsys, entry):  # noqa: F811
    taken = []

    def retry(path, sign_whole=None, signing=None):
        taken.append((path, sign_whole, signing))
        raise payment.PaymentError("stop")
    _buy(door, monkeypatch, capsys, REQUEST, TXID, KEPT)
    for module in ("cli", "scripts.brc31_helpers"):
        monkeypatch.setattr(payment, "retry_payment", retry)
        monkeypatch.setattr(f"{module}.retry_payment", retry, raising=False)
    _retry(monkeypatch, capsys, entry, "--sign-multipart", "on", *REQUEST)
    _retry(monkeypatch, capsys, entry, *REQUEST, "--sign-multipart-whole")
    path = payment.PENDING_DIR.parent / "closed" / f"{TXID}.json"
    assert taken == [(path, None, "on"), (path, True, None)]


# --- an action's own record ---------------------------------------------------------------------

@ENTRIES
def test_a_closed_action_s_record_is_found_by_the_action(
        asked, door, monkeypatch, capsys, entry):  # noqa: F811
    assert _execute(monkeypatch, capsys)[0] == 0
    other = dict(ACTION, description="another")
    door.now[0] += 60
    asked.how = {"txid": SECOND}
    assert _execute(monkeypatch, capsys, other)[0] == 0
    disk, looks = _disk(), asked.looks
    # The same action in another spelling, as for `execute-action`.
    same = {"labels": ["app:x402"], "outputs": [{"lockingScript": "51 ", "satoshis": 1.0}],
            "description": "inscribe", "options": {"noSend": False}}
    for action in (ACTION, same):
        for argv in ([json.dumps(action)], [" " + json.dumps(action, indent=1), "--again"]):
            code, _, said = _retry(monkeypatch, capsys, entry, *argv)
            assert code == 1 and all(word in said for word in WAS_SENT) and SECOND not in said
    assert len(asked.waits) == 2 and asked.looks == looks and _disk() == disk


@ENTRIES
def test_an_open_action_s_record_is_found_and_the_wallet_is_asked_nothing(
        asked, door, net, monkeypatch, capsys, entry):  # noqa: F811
    asked.how = LATE
    _execute(monkeypatch, capsys)
    calls = len(net.wallet_calls)
    code, _, said = _retry(monkeypatch, capsys, entry, json.dumps(ACTION))
    assert code == 1 and "MAY STILL BE SENT" in said
    assert len(asked.waits) == 1 and asked.looks == 0 and len(net.wallet_calls) == calls


@ENTRIES
def test_of_an_action_asked_for_twice_the_newest_is_taken_and_each_is_named(
        asked, door, monkeypatch, capsys, entry):  # noqa: F811
    _execute(monkeypatch, capsys)
    door.now[0] += 60
    asked.how = LATE
    _execute(monkeypatch, capsys, ACTION, "--again")
    code, _, said = _retry(monkeypatch, capsys, entry, json.dumps(ACTION))
    assert code == 1 and "MAY STILL BE SENT" in said and "WAS SENT" not in said
    [line] = [each for each in said.splitlines() if "2 records here" in each]
    assert line.index(str(_files("pending")[0])) < line.index(str(_files("closed")[0]))
    assert len(asked.waits) == 2


@ENTRIES
def test_an_action_with_no_record_is_said_in_one_line(
        asked, net, monkeypatch, capsys, entry):  # noqa: F811
    _execute(monkeypatch, capsys)
    calls = len(net.wallet_calls)
    code, _, said = _retry(monkeypatch, capsys, entry, json.dumps(NO_SEND))
    assert code == 1 and "This action has no record here" in said and TXID not in said
    assert len(asked.waits) == 1 and asked.looks == 0 and len(net.wallet_calls) == calls


# --- how what is given is read ------------------------------------------------------------------

@ENTRIES
@pytest.mark.parametrize("argv,says", [
    (['{"outputs": ['], "Expecting value"), (['{"description": "x"}'], "names no outputs"),
    (["/a/record.json", "POST"], "is given alone"), (["record.json", URL, BODY], "is given alone"),
    (["/a/record.json"], "Record \"/a/record.json\" is gone")],
    ids=["JSON cut short", "no action", "a path and more", "a path in a method's place", "a path"])
def test_what_is_none_of_the_three_is_a_stop(
        asked, door, net, monkeypatch, capsys, entry, argv, says):  # noqa: F811
    code, out, said = _retry(monkeypatch, capsys, entry, *argv)
    assert code == 1 and says in (out["message"] if entry == "helpers" else said)
    assert asked.waits == [] and net.wallet_calls == [] and door.requests == []


def _with(flag, words):
    """``flag`` at every place among ``words``."""
    return [[*words[:at], flag, *words[at:]] for at in range(len(words) + 1)]


@ENTRIES
@pytest.mark.parametrize("flag", ["--pay-again", "--again"])
def test_a_flag_among_the_words_of_retry_payment_is_no_word_of_the_request(
        asked, door, monkeypatch, capsys, entry, flag):  # noqa: F811
    asked.how = {"txid": TXID, "tx": [1, 2, 3]}
    _buy(door, monkeypatch, capsys, REQUEST, TXID, KEPT)
    asked.how = {"txid": TXID}
    assert _execute(monkeypatch, capsys)[0] == 0
    path = str(payment.PENDING_DIR.parent / "closed" / f"{TXID}.json")
    for argv in [*_with(flag, REQUEST), *_with(flag, [path])]:
        _asks_about(door, monkeypatch, TXID, KEPT)
        code, out, said = _retry(monkeypatch, capsys, entry, *argv)
        assert code == 0 and out["payment"]["txid"] == TXID, (argv, said)
    for argv in _with(flag, [json.dumps(ACTION)]):
        code, _, said = _retry(monkeypatch, capsys, entry, *argv)
        assert code == 1 and all(word in said for word in WAS_SENT), (argv, said)
    for argv in _with(flag, REQUEST[:2]):
        code, _, said = _retry(monkeypatch, capsys, entry, *argv)
        assert code == 1 and NO_RECORD in said, (argv, said)
    assert len(door.actions) == 0 and len(asked.waits) == 2


@ENTRIES
def test_a_flag_among_the_words_of_pay_is_no_word_of_the_request(
        door, monkeypatch, capsys, entry):  # noqa: F811
    _buy(door, monkeypatch, capsys, REQUEST, TXID, KEPT)
    sent = []

    def paid(method, url, body=None, pay_again=False, **more):
        sent.append((method, url, body, pay_again))
        raise payment.PaymentError("stop")
    for module in (payment, cli):
        monkeypatch.setattr(module, "paid_request", paid)
    for argv in _with("--pay-again", REQUEST):
        assert _run(monkeypatch, capsys, entry, "pay", *argv)[0] == 1
    assert sent == [(*REQUEST, True)] * 4
    for argv in [*_with("--again", REQUEST), *_with("--again", REQUEST[:2])]:     # not `pay`'s
        code, _, said = _run(monkeypatch, capsys, entry, "pay", *argv)
        assert code == (1 if entry == "helpers" else 2)
        assert ("pay takes no --again: to buy this request again on purpose, give --pay-again"
                in said)
    assert len(sent) == 4


# --- a record's path is followed ----------------------------------------------------------------

@ENTRIES
def test_an_action_s_open_path_is_followed_once_it_has_closed(
        asked, monkeypatch, capsys, entry):  # noqa: F811
    _execute(monkeypatch, capsys)
    moved = payment.PENDING_DIR / _files("closed")[0].name
    assert not moved.exists()
    code, _, said = _retry(monkeypatch, capsys, entry, str(moved))
    assert code == 1 and all(word in said for word in WAS_SENT) and "is gone" not in said
    assert len(asked.waits) == 1


@ENTRIES
def test_a_payment_s_open_path_is_followed_by_either_of_its_names(
        door, monkeypatch, capsys, entry):  # noqa: F811
    _buy(door, monkeypatch, capsys, REQUEST, TXID, KEPT)
    door.status.append(answer(200, SERVED))
    code, out, _ = _retry(monkeypatch, capsys, entry, str(payment.PENDING_DIR / f"{TXID}.json"))
    assert code == 0 and out["payment"]["recovered"] == "door_kept_copy"


# --- the wallet's list ---------------------------------------------------------------------------

def test_an_all_zero_txid_names_no_action():
    assert metanet._named({"txid": "0" * 64, "reference": "r"}) == "r"
    assert metanet._named({"txid": SECOND, "reference": "r"}) == SECOND
    nameless = {"txid": "0" * 64, "description": "x"}
    assert metanet._named(nameless) == nameless
