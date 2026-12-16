"""A payment the wallet listed as sent, or made, and no longer shows as sent.

Both real wallets (the TypeScript wallet-toolbox inside MetaNet Client, and
the Rust toolbox the bsv-wallet daemon runs) leave a failed action out of
listActions, so a refused broadcast reads as "not listed", never as
"failed".  The helper holds no proof either way of what the network has, so
it says what the wallet listed and when, and what to do: never that the
money is lost, not lost, or anyone's.

No real wallet or network is touched; the clock is the fixture's.
"""
from __future__ import annotations

import pytest

from lib import payment
from test_found_payment import _lost, _record, _wallet
from test_payment_retry import URL, server  # noqa: F401  (fixture)
from test_money_sequences import _listing, _says_nothing_of_the_world

STOP_WORDS = "Do not pay again: give this record to service.example.test's operator"


def _found_sent_then(server, monkeypatch, later):
    """pay: the answer is lost, the wallet lists the payment `sending`, no source has
    it, the quote ends.  Then the wallet's listing becomes ``later``."""
    outcomes, actions, calls, _, now, _ = server
    listing, _ = _listing(["sending"])
    _wallet(monkeypatch, server, _lost, listing)
    with pytest.raises(payment.PaymentError, match="did not present it"):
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


def test_a_sent_payment_the_wallet_stops_listing_is_said_as_listed_and_then_unlisted(
        server, net, monkeypatch):
    path, actions = _found_sent_then(server, monkeypatch, [None])
    for words in _stops(path):
        _says_nothing_of_the_world(words)
        assert "Your wallet does not list it (asked at" in words and STOP_WORDS in words, words
    assert len(actions) == 1


def test_a_made_never_sent_payment_the_wallet_does_not_list_is_not_said_at_the_door():
    record = {"server": "https://d.example.test", "satoshis": 5, "expires_at": 10_000.0,
              "created_at": 9_700.0, "txid": "ab" * 32, "payment": {}, "state": "presenting"}
    words = payment._money(record, payment.LISTS_NOTHING, now=11_000.0)
    _says_nothing_of_the_world(words)
    assert "This helper has not presented it to d.example.test" in words, words
    assert "Your wallet does not list it (asked at" in words and "Do not pay again" in words


def test_a_sent_payment_then_a_wallet_that_cannot_be_asked_makes_no_flat_claim(
        server, net, monkeypatch):
    path, actions = _found_sent_then(server, monkeypatch, ["raise"])
    for words in _stops(path):
        _says_nothing_of_the_world(words)
        assert "Your wallet could not be asked (at" in words and STOP_WORDS in words, words
    assert len(actions) == 1


def test_a_sent_payment_later_listed_unsent_dates_each_status_to_its_look(
        server, net, monkeypatch):
    path, actions = _found_sent_then(server, monkeypatch, ["unsigned"])
    for words in _stops(path):
        assert "(status sending, asked at" in words, words
        assert "Your wallet lists it as not sent (asked at" in words and STOP_WORDS in words
    assert len(actions) == 1
