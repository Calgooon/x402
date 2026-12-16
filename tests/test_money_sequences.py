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


def test_fold5_a_found_sent_payment_the_wallet_now_lists_failed_is_not_said_paid(
        server, net, monkeypatch, mode):
    """(a) The wallet listed T sending; no source had it; its broadcast was refused,
    so the wallet now lists it failed, or (both real wallets) no longer lists it.
    The helper says what it saw, and only the conditional about the operator."""
    outcomes, actions, calls, _, now, _ = server
    listing, seen = _listing(["sending"], mode)
    _wallet(monkeypatch, server, _lost, listing)
    with pytest.raises(payment.PaymentError, match="was not delivered"):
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
            assert "now lists it as failed" in words, words
            assert ("if the network never took it, nothing was paid and your coins are yours"
                    in words)
        else:
            assert "asked now, does not list it as sent" in words, words
            assert "if the network never took it, nothing was paid;" in words, words
        assert "the money is not lost" not in words and "nothing to run again" not in words
        assert "Your wallet made payment" not in words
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
    assert "held by the wallet" not in words and "wallet holds" not in words
    assert "no longer holds it" in words and "nothing was paid" in words
    assert "closed (no-payment-found)" in words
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
    assert "has not sent it" not in words and "nothing is paid" not in words
    assert "held by the wallet" not in words
    assert "it could not be asked now, so whether it has since been sent is unknown" in words
    assert "do not pay again until it can be asked" in words
    assert len(actions) == 1 and len(calls) == 1


def test_fold5_no_answer_and_a_wallet_that_cannot_be_asked_in_the_grace_is_unknown(
        server, net, monkeypatch, mode):
    """(d) createAction got no answer; inside the 15 minutes after the quote,
    retry-payment runs while listActions fails.  The wallet was not asked: it is
    not said to list nothing, and nothing is not said to be paid."""
    outcomes, actions, calls, _, now, _ = server
    listing, _ = _listing(["raise"], mode)
    _wallet(monkeypatch, server, _lost, listing)
    with pytest.raises(payment.PaymentError, match="UNKNOWN"):
        payment.paid_request("POST", URL)
    path, record = _record()
    now[0] = record["expires_at"] + 60
    with pytest.raises(payment.PaymentError) as stop:
        payment.retry_payment(path)
    words = str(stop.value)
    assert "lists no payment" not in words and "nothing was paid" not in words.lower()
    assert "could not be asked" in words and "UNKNOWN" in words
    assert len(actions) == 1 and len(calls) == 1
