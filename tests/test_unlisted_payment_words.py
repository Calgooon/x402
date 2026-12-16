"""A payment the wallet listed as sent, or made, and no longer shows as sent.

Both real wallets (the TypeScript wallet-toolbox inside MetaNet Client, and
the Rust toolbox the bsv-wallet daemon runs) leave a failed action out of
listActions, so a refused broadcast reads as "not listed", never as
"failed".  The helper then holds no proof the network took the payment, so it
says only the conditional: if the network took it, the operator can take it
in; if not, nothing was paid.  Never the flat "the money is not lost".

No real wallet or network is touched; the clock is the fixture's.
"""
from __future__ import annotations

import pytest

from lib import payment
from test_found_payment import _lost, _record, _wallet
from test_payment_retry import URL, server  # noqa: F401  (fixture)
from test_money_sequences import _listing

CONDITIONAL = "if the network never took it, nothing was paid"


def _found_sent_then(server, monkeypatch, later):
    """pay: the answer is lost, the wallet lists the payment `sending`, no source has
    it, the quote ends.  Then the wallet's listing becomes ``later``."""
    outcomes, actions, calls, _, now, _ = server
    listing, _ = _listing(["sending"])
    _wallet(monkeypatch, server, _lost, listing)
    with pytest.raises(payment.PaymentError, match="was not delivered"):
        payment.paid_request("POST", URL)
    path, record = _record()
    listing, _ = _listing(later)
    _wallet(monkeypatch, server, _lost, listing)
    now[0] = record["expires_at"] + 60
    return path, actions


def _stops(path):
    for run in (lambda: payment.paid_request("POST", URL), lambda: payment.retry_payment(path)):
        with pytest.raises(payment.PaymentError) as stop:
            run()
        yield str(stop.value)


def test_a_sent_payment_the_wallet_stops_listing_is_not_said_with_the_operator(
        server, net, monkeypatch):
    path, actions = _found_sent_then(server, monkeypatch, [None])
    for words in _stops(path):
        assert "the money is not lost" not in words, words
        assert CONDITIONAL in words, words
    assert len(actions) == 1


def test_a_made_never_sent_payment_the_wallet_does_not_list_is_not_said_at_the_door():
    h = payment.History("made", txid="ab" * 32, sends=0, sats=5, host="d.example.test",
                        expires_at=10_000.0)
    said = payment.money_words(h, payment.LISTS_NOTHING, payment.CLOCK_LATER)
    assert payment.COINS_AT_DOOR not in said.tags, said.text
    assert {payment.OPERATOR_IF, payment.MAYBE_PAID} <= said.tags, said.text


def test_a_sent_payment_then_a_wallet_that_cannot_be_asked_makes_no_flat_claim(
        server, net, monkeypatch):
    path, actions = _found_sent_then(server, monkeypatch, ["raise"])
    for words in _stops(path):
        assert "the money is not lost" not in words, words
        assert CONDITIONAL in words and "could not be asked" in words, words
    assert len(actions) == 1


def test_a_sent_payment_later_listed_unsent_names_no_status_the_look_did_not_give(
        server, net, monkeypatch):
    path, actions = _found_sent_then(server, monkeypatch, ["unsigned"])
    for words in _stops(path):
        assert "status sending" not in words, words
        assert "not sent" in words and CONDITIONAL in words, words
    h = payment.History("sent", txid="ab" * 32, status="sending", seen_at=9_000.0, sats=5,
                        host="d.example.test", expires_at=10_000.0)
    said = payment.money_words(h, payment.LISTS_UNSENT, payment.CLOCK_LATER)
    assert "sending" not in said.text, said.text
    assert len(actions) == 1
