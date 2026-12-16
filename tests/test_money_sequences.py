"""The four sequences the fourth round of reviews found, end to
end through the fake wallet, each under every way a wallet lists a failed
action (MODES).  At 8a10739 each printed a sentence about the
buyer's money that was false, or unknown said as fact; each sentence now
comes from payment.money_words (test_money_words.py holds its table).

No real wallet or network is touched; the clock is the fixture's.
"""
from __future__ import annotations
import json

import pytest
import requests

from lib import payment
from test_found_payment import _lost, _record, _wallet
from test_payment_retry import URL, server  # noqa: F401  (fixture)

TXID = "ab" * 32


# How a wallet's listActions shows a failed action, one mode per real behaviour.
# Both real wallets leave it out: the TypeScript wallet-toolbox (MetaNet Client)
# lists only completed, unprocessed, sending, unproven, unsigned, nosend and
# nonfinal by default (src/storage/methods/listActionsKnex.ts, `stati`), and the
# Rust toolbox the bsv-wallet daemon runs filters by the same seven
# (src/storage/sqlx/storage_sqlx/transactions.rs, `valid_statuses`).  A wallet
# that lists failed rows is allowed by BRC-100, so the helper is tested on both.
OMITS_FAILED, LISTS_FAILED = "omits-failed", "lists-failed"
MODES = (OMITS_FAILED, LISTS_FAILED)


@pytest.fixture(params=MODES)
def mode(request):
    return request.param


def _listing(states, mode=OMITS_FAILED):
    """listActions: our script as ``states[0]`` (a status, or "raise"), then each next one
    on each later look (a look is every call at one moment); the last state repeats.
    A failed state ("failed", or "failed-sent" for a payment it had sent) is listed
    only by a wallet in ``LISTS_FAILED`` mode; the real ones show nothing."""
    seen = []

    def listing(now, actions):
        if not seen or seen[-1][0] != now[0]:
            seen.append((now[0], states[min(len(seen), len(states) - 1)]))
        state = seen[-1][1]
        if state == "raise":
            raise requests.ConnectionError("the wallet dropped the connection")
        if state is None or (mode == OMITS_FAILED and state in ("failed", "failed-sent")):
            return 0, []
        script = actions[0]["outputs"][0]["lockingScript"]
        txid = TXID if state in ("sending", "unproven", "failed-sent") else ""
        status = "failed" if state == "failed-sent" else state
        return 1, [{"txid": txid, "status": status, "outputs": [{"lockingScript": script}]}]
    return listing, seen


# Words that state where the money is, or whether it was paid: never said.
WORLD = ("nothing was paid", "nothing is paid", "nothing has been paid", "coins are yours",
         "your coins", "money is not lost", "held by the wallet", "derived key",
         "may have paid", "made no payment.", "made no payment (", "never sent later")


def _says_nothing_of_the_world(words: str) -> None:
    for claim in WORLD:
        assert claim not in words.lower(), (claim, words)


def test_fold5_a_found_sent_payment_the_wallet_now_lists_failed_is_not_said_paid(
        server, net, monkeypatch, mode):
    """(a) The wallet listed T sending; no source had it; its broadcast was refused,
    so the wallet now lists it failed, or (both real wallets) no longer lists it.
    The helper says what it saw, and only the conditional about the operator."""
    outcomes, actions, calls, _, now, _ = server
    listing, seen = _listing(["sending"], mode)
    _wallet(monkeypatch, server, _lost, listing)
    with pytest.raises(payment.PaymentError, match="did not present it"):
        payment.paid_request("POST", URL)
    path, record = _record()
    assert record["UNDELIVERED"] and record["txid"] == TXID
    listing, seen = _listing(["failed-sent"], mode)      # the broadcast was refused
    _wallet(monkeypatch, server, _lost, listing)
    now[0] = record["expires_at"] + 60
    for run in (lambda: payment.paid_request("POST", URL), lambda: payment.retry_payment(path)):
        with pytest.raises(payment.PaymentError) as stop:
            run()
        words = str(stop.value)
        if mode == LISTS_FAILED:
            assert "Your wallet lists it as failed (asked at" in words, words
        else:
            assert "Your wallet does not list it (asked at" in words, words
        _says_nothing_of_the_world(words)
        assert "Do not pay again: give this record to" in words
        assert "Your wallet answered with payment" not in words
    assert seen and len(actions) == 1 and len(calls) == 1
    assert bool(json.loads(path.read_text()).get("wallet_failed_at")) == (mode == LISTS_FAILED)


@pytest.mark.parametrize("dropped", ["failed", None], ids=["listed-failed", "not-listed"])
def test_fold5_an_unsent_payment_the_owner_aborted_is_not_said_held(server, net, monkeypatch,
                                                                    dropped, mode):
    """(b) The wallet listed an unsent payment; the owner rejected it (failed, or no
    longer listed).  Nothing was paid, the coins are free, the record closes."""
    outcomes, actions, calls, _, now, _ = server
    listing, _ = _listing(["unsigned", "unsigned", dropped], mode)
    _wallet(monkeypatch, server, _lost, listing)
    with pytest.raises(payment.PaymentError) as stop:
        payment.paid_request("POST", URL)
    words = str(stop.value)
    _says_nothing_of_the_world(words)
    assert "Your wallet had listed an unsent payment for this request, then" in words
    assert "If the network has a payment for this request" in words
    assert "`pay` will make a new payment" in words and "closed (no-payment-found)" in words
    assert list(payment.PENDING_DIR.glob("*.json")) == []
    [closed] = list((payment.PENDING_DIR.parent / "closed").glob("*.json"))
    assert json.loads(closed.read_text())["state"] == payment.NO_PAYMENT_STATE
    assert len(actions) == 1 and len(calls) == 1


def test_fold5_an_unsent_finding_then_a_wallet_that_cannot_be_asked_is_unknown(
        server, net, monkeypatch, mode):
    """(c) The wallet listed an unsent payment, then could not be asked (it may have
    been approved and sent since).  Unknown, said as unknown."""
    outcomes, actions, calls, _, now, _ = server
    listing, _ = _listing(["unsigned", "raise"], mode)
    _wallet(monkeypatch, server, _lost, listing)
    with pytest.raises(payment.PaymentError) as stop:
        payment.paid_request("POST", URL)
    words = str(stop.value)
    _says_nothing_of_the_world(words)
    assert "as not yet sent (status unsigned, asked at" in words, words
    assert "Your wallet could not be asked (at" in words, words
    assert "`pay` and `retry-payment` take up this same record" in words
    assert len(actions) == 1 and len(calls) == 1


def test_fold5_no_answer_and_a_wallet_that_cannot_be_asked_in_the_grace_is_unknown(
        server, net, monkeypatch, mode):
    """(d) createAction got no answer; inside the 15 minutes after the quote,
    retry-payment runs while listActions fails.  The wallet was not asked: it is
    not said to list nothing, and nothing is not said to be paid."""
    outcomes, actions, calls, _, now, _ = server
    listing, _ = _listing(["raise"], mode)
    _wallet(monkeypatch, server, _lost, listing)
    with pytest.raises(payment.PaymentError, match="could not be asked"):
        payment.paid_request("POST", URL)
    path, record = _record()
    now[0] = record["expires_at"] + 60
    with pytest.raises(payment.PaymentError) as stop:
        payment.retry_payment(path)
    words = str(stop.value)
    assert "lists no payment" not in words
    _says_nothing_of_the_world(words)
    assert "Your wallet could not be asked (at" in words
    assert "reject it there; `pay` will not pay for this request again before" in words
    assert len(actions) == 1 and len(calls) == 1


# --- the sixth read's sequences: a payment the wallet no longer lists, or never listed ---

def test_an_unsent_payment_signed_and_refused_between_two_looks_is_not_said_unpaid(
        server, net, monkeypatch, mode):
    """[gone-signed]: the answer is lost; the wallet lists the payment unsent
    (signed, being broadcast); between two looks its broadcast is refused and it
    lists it failed, or (both real wallets) no longer lists it.  The network may
    have it anyway.  The helper says what the wallet listed and when, the
    conditional, and what pay does next; then pay does exactly that."""
    outcomes, actions, calls, _, now, _ = server
    listing, seen = _listing(["unprocessed", "failed"], mode)
    _wallet(monkeypatch, server, _lost, listing)
    with pytest.raises(payment.PaymentError) as stop:
        payment.paid_request("POST", URL)
    words = str(stop.value)
    _says_nothing_of_the_world(words)
    assert "Your wallet had listed an unsent payment for this request, then" in words, words
    assert "If the network has a payment for this request, service.example.test's operator" in words
    assert words.rstrip().endswith(".") and "`pay` will make a new payment." in words
    assert len(actions) == 1
    # The instruction was pay's: the next pay makes a new payment.
    calls.clear()
    outcomes.append((200, {"ok": True}, True))
    listing, _ = _listing([None], mode)
    _wallet(monkeypatch, server, _pays(monkeypatch), listing)
    assert payment.paid_request("POST", URL).status_code == 200
    assert len(actions) == 2


def _pays(monkeypatch):
    """createAction answers with a real payment."""
    import test_payment_retry
    from conftest import FakeResponse
    from test_found_payment import _payment_bundle

    def create(now, params):
        txid, bundle, _, _ = _payment_bundle(params["outputs"][0]["lockingScript"])
        monkeypatch.setattr(test_payment_retry, "TXID", txid)
        return FakeResponse(body={"txid": txid, "tx": list(bundle)})
    return create


def test_a_request_the_wallet_never_listed_a_payment_for_is_not_said_unpaid(
        server, net, monkeypatch, mode, capsys):
    """The never-listed twin: the answer is lost, and a sign, a refused broadcast
    and the failed mark all come before the first look.  At every step the
    sentence says what the wallet listed and when, and ends on what pay does
    next; and pay does that next."""
    outcomes, actions, calls, _, now, _ = server
    listing, _ = _listing(["failed"], mode)
    _wallet(monkeypatch, server, _lost, listing)
    with pytest.raises(payment.PaymentError) as stop:        # inside the quote
        payment.paid_request("POST", URL)
    words = str(stop.value)
    _says_nothing_of_the_world(words)
    assert ("lists no payment for this request (asked at" in words
            or "lists a payment for this request only as failed (asked at" in words), words
    assert "`pay` and `retry-payment` take up this same record" in words
    path, record = _record()
    now[0] = record["expires_at"] + 60                        # in the grace
    with pytest.raises(payment.PaymentError) as stop:
        payment.paid_request("POST", URL)
    words = str(stop.value)
    _says_nothing_of_the_world(words)
    assert "`pay` will not pay for this request again before" in words, words
    assert len(actions) == 1
    now[0] = record["expires_at"] + payment.SHEET_GRACE + 60  # after it
    calls.clear()
    outcomes.append((200, {"ok": True}, True))
    _wallet(monkeypatch, server, _pays(monkeypatch), listing)
    capsys.readouterr()
    assert payment.paid_request("POST", URL).status_code == 200
    said = capsys.readouterr().err
    _says_nothing_of_the_world(said)
    assert "If the network has a payment for this request" in said, said
    assert "`pay` will make a new payment." in said and len(actions) == 2


def test_a_refusal_the_wallet_then_lists_as_failed_does_not_contradict_itself(
        server, net, monkeypatch):
    """The wallet answered no, and lists one only as failed: the sentence gives both
    as what the wallet said, never "made no payment" beside "lists one"."""
    from conftest import FakeResponse
    from test_one_answer_folds import _failed_listing
    outcomes, actions, calls, _, now, _ = server
    _wallet(monkeypatch, server, lambda now, params: FakeResponse(400, {"message": "no"}),
            _failed_listing)
    with pytest.raises(payment.PaymentError) as stop:
        payment.paid_request("POST", URL)
    words = str(stop.value)
    _says_nothing_of_the_world(words)
    assert "Your wallet answered that it refused to make the payment (asked at" in words, words
    assert "Your wallet lists a payment for this request only as failed (asked at" in words
    assert "If the network has a payment for this request" in words
